import asyncio
import hmac
import json
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
import stripe
from fastapi import HTTPException, Request
from iceaxe import DBConnection, delete, select
from waymark import RetryPolicy, Workflow, action, workflow

from mountaineer.config import get_config

from mountaineer_billing import (
    AutoRefill,
    BillingDependencies,
    Prepaid,
    ResourceExhausted,
    UsageAlreadyRecorded,
)
from mountaineer_billing.__tests__ import conf_models as models
from mountaineer_billing.__tests__.daemons.payloads import (
    API_VERSION,
    build_customer_payload,
    build_one_time_price,
)
from mountaineer_billing.daemons.materialize_subscriptions import (
    MaterializedSubscriptionState,
    MaterializeSubscriptions,
    MaterializeSubscriptionsRequest,
    build_materialized_subscription_state,
    load_materialization_context,
    persist_materialized_subscription_state,
)
from mountaineer_billing.daemons.reload_stripe_object import (
    upsert_stripe_object_snapshot,
)
from mountaineer_billing.dependencies.metered import new_database_session
from mountaineer_billing.dependencies.stripe import PREPAID_TERMS_KEY
from mountaineer_billing.stripe.v2026_03_25_dahlia.models.checkout import Session
from mountaineer_billing.webhook import stripe_webhook

pytestmark = pytest.mark.asyncio
METER = models.MeteredID.ITEM_GENERATION
PACK = models.ProductID.ONEOFF_50_ITEMS


def grant(user: models.User) -> models.ResourceAccess:
    return models.ResourceAccess(
        user_id=user.id, product_id=PACK, is_perpetual=True, started_datetime=None
    )


async def test_prepaid_usage(
    config: models.AppConfig, db_connection: DBConnection, user: models.User
) -> None:
    account = Prepaid(config, db_connection, user, METER)
    assert await account.balance() == 0
    assert await account.refill_status() is None
    with pytest.raises(ResourceExhausted):
        async with account.usage():
            pytest.fail("Work started without credits")
    resources = [
        grant(user),
        models.ResourceAccess(
            product_id=models.ProductID.SUBSCRIPTION_GOLD,
            user_id=user.id,
            started_datetime=None,
        ),
    ]
    await db_connection.insert(resources)
    allocation = BillingDependencies.get_user_allocation_metered(config, resources)[
        METER
    ]
    assert (allocation.perpetual, allocation.variable) == (50, 20)
    assert await account.balance() == 50
    with pytest.raises(ValueError, match="minimum"):
        async with account.usage(minimum=True):
            pytest.fail("A boolean cannot reserve credits")
    async with account.usage() as debit:
        assert debit(0) == 0
    assert await db_connection.exec(select(models.MeteredUsage)) == []
    with pytest.raises(ResourceExhausted):
        async with account.usage() as debit:
            debit(25)
            debit(26)
    with pytest.raises(RuntimeError):
        async with account.usage() as debit:
            debit(20)
            raise RuntimeError("work failed")
    assert await account.balance() == 50
    async with account.usage() as debit:
        with pytest.raises(ValueError):
            debit(-1)
        assert debit(30) == 30
    with pytest.raises(ResourceExhausted):
        async with account.usage(minimum=21):
            pytest.fail("Insufficient minimum")
    async with account.usage(cap_at_balance=True) as debit:
        assert debit(30) == 20
    assert await account.balance() == 0
    [row] = await db_connection.exec(select(models.MeteredUsage))
    assert row.is_perpetual and row.metered_usage == 50


async def test_concurrent_spending(
    config: models.AppConfig, db_connection: DBConnection, user: models.User
) -> None:
    await db_connection.insert([grant(user)])

    ready = asyncio.Barrier(2)

    async def spend() -> int:
        async with new_database_session(config) as db:
            await ready.wait()
            try:
                async with Prepaid(config, db, user, METER).usage() as debit:
                    return debit(50)
            except ResourceExhausted:
                return 0

    assert sorted(await asyncio.gather(spend(), spend())) == [0, 50]


def refill_config(config: models.AppConfig) -> models.AppConfig:
    return config.model_copy(
        update={
            "BILLING_MODELS": config.BILLING_MODELS.model_copy(
                update={
                    "AUTO_REFILL": models.AutoRefill,
                    "REFILL_PAYMENT": models.RefillPayment,
                }
            ),
            "STRIPE_WEBHOOK_SECRET": "secret",
            "STRIPE_API_KEY": "sk_test_example",
        }
    )


@dataclass(frozen=True)
class StripeMocks:
    setup: AsyncMock
    create: AsyncMock
    confirm: AsyncMock
    retrieve: AsyncMock
    cancel: AsyncMock


@pytest.fixture
def payments(user: models.User, monkeypatch: pytest.MonkeyPatch) -> StripeMocks:
    monkeypatch.setattr(
        "mountaineer_billing.webhook.ReloadStripeObject.run", AsyncMock()
    )
    monkeypatch.setattr(
        stripe.Customer,
        "create_async",
        AsyncMock(return_value=stripe.Customer.construct_from({"id": "cus_1"}, None)),
    )
    session = stripe.checkout.Session.construct_from(
        {
            "id": "cs_1",
            "url": "https://example.com/card",
            "mode": "setup",
            "customer": "cus_1",
            "status": "complete",
            "client_reference_id": str(user.id),
            "setup_intent": {
                "object": "setup_intent",
                "customer": "cus_1",
                "status": "succeeded",
                "usage": "off_session",
                "payment_method": "pm_1",
            },
        },
        None,
    )
    mocks = StripeMocks(
        setup=AsyncMock(return_value=session),
        create=AsyncMock(return_value=intent("requires_confirmation")),
        confirm=AsyncMock(return_value=intent("succeeded")),
        retrieve=AsyncMock(),
        cancel=AsyncMock(return_value=intent("canceled")),
    )
    monkeypatch.setattr(stripe.checkout.Session, "create_async", mocks.setup)
    monkeypatch.setattr(
        stripe.checkout.Session, "retrieve_async", AsyncMock(return_value=session)
    )
    monkeypatch.setattr(stripe.PaymentIntent, "create_async", mocks.create)
    monkeypatch.setattr(stripe.PaymentIntent, "confirm_async", mocks.confirm)
    monkeypatch.setattr(stripe.PaymentIntent, "retrieve_async", mocks.retrieve)
    monkeypatch.setattr(stripe.PaymentIntent, "cancel_async", mocks.cancel)
    return mocks


@pytest.fixture
def account(
    config: models.AppConfig,
    db_connection: DBConnection,
    user: models.User,
    payments: StripeMocks,
) -> Prepaid:
    return Prepaid(refill_config(config), db_connection, user, METER)


def intent(status: str, intent_id: str = "pi_1") -> stripe.PaymentIntent:
    return stripe.PaymentIntent.construct_from(
        {
            "id": intent_id,
            "object": "payment_intent",
            "amount": 1999,
            "currency": "usd",
            "customer": "cus_1",
            "payment_method": "pm_1",
            "amount_received": 1999 if status == "succeeded" else 0,
            "status": status,
        },
        None,
    )


async def deliver(
    account: Prepaid,
    event_type: str = "checkout.session.completed",
    obj: dict[str, object] | None = None,
    secret: bytes = b"secret",
    event_id: str | None = None,
) -> None:
    payload = json.dumps(
        {
            "object": "event",
            "api_version": API_VERSION,
            "created": 1,
            "livemode": False,
            "pending_webhooks": 0,
            "type": event_type,
            "id": event_id or f"evt_{event_type}",
            "data": {"object": obj or {"object": "checkout.session", "id": "cs_1"}},
        }
    ).encode()
    now = int(time.time())
    sig = hmac.digest(secret, str(now).encode() + b"." + payload, "sha256").hex()
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "headers": [(b"stripe-signature", f"t={now},v1={sig}".encode())],
        },
        AsyncMock(return_value={"type": "http.request", "body": payload}),
    )
    await stripe_webhook(request, account.config, account.db)


@pytest.mark.parametrize("missing", ["STRIPE_API_KEY", "STRIPE_WEBHOOK_SECRET"])
async def test_webhook_requires_both_stripe_credentials(
    config: models.AppConfig,
    db_connection: DBConnection,
    user: models.User,
    missing: str,
) -> None:
    config = refill_config(config).model_copy(update={missing: ""})
    account = Prepaid(config, db_connection, user, METER)
    with pytest.raises(HTTPException) as exc:
        await deliver(account, secret=config.STRIPE_WEBHOOK_SECRET.encode())
    assert exc.value.status_code == 503
    assert await db_connection.exec(select(models.StripeEvent)) == []


async def test_checkout_requires_a_synced_pack_for_this_meter(
    account: Prepaid,
    payments: StripeMocks,
) -> None:
    for product in (models.ProductID.SUBSCRIPTION_GOLD, PACK):
        with pytest.raises(ValueError, match="one-time price|synced price"):
            await account.checkout(
                product_id=product,
                price_id=models.PriceID.DEFAULT,
                success_url="https://example.com",
                cancel_url="https://example.com",
            )
    payments.setup.assert_not_awaited()
    assert account.user.stripe_customer_id is None


@pytest.mark.parametrize(
    "url, error",
    [
        (None, "Missing Stripe Checkout URL"),
        ("https://example.com/pay", "does not match"),
    ],
)
async def test_checkout_rejects_invalid_session_before_redirect(
    url: str | None,
    error: str,
    account: Prepaid,
    payments: StripeMocks,
) -> None:
    await account.db.insert(
        [
            models.ProductPrice(
                product_id=PACK,
                price_id=models.PriceID.DEFAULT,
                frequency=models.PriceBillingInterval.ONETIME,
                stripe_price_id="price_stale",
            )
        ]
    )
    payments.setup.return_value = stripe.checkout.Session.construct_from(
        {
            "id": "cs_stale",
            "customer": "cus_1",
            "currency": "usd",
            "amount_total": 999,
            "url": url,
        },
        None,
    )
    with pytest.raises(ValueError, match=error):
        await account.checkout(
            product_id=PACK,
            price_id=models.PriceID.DEFAULT,
            success_url="https://example.com",
            cancel_url="https://example.com",
        )
    assert await account.db.exec(select(models.StripeObject)) == []


@pytest_asyncio.fixture
async def purchase(
    config: models.AppConfig,
    user: models.User,
    db_connection: DBConnection,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Prepaid, dict[str, Any]]:
    config = config.model_copy(
        update={"STRIPE_API_KEY": "sk_test_example", "STRIPE_WEBHOOK_SECRET": "secret"}
    )
    account = Prepaid(config, db_connection, user, METER)
    mapping = models.ProductPrice(
        product_id=PACK,
        price_id=models.PriceID.DEFAULT,
        frequency=models.PriceBillingInterval.ONETIME,
        stripe_price_id="price_pack",
    )
    await db_connection.insert([mapping])
    customer = AsyncMock(
        return_value=stripe.Customer.construct_from({"id": "cus_pack"}, None)
    )
    create = AsyncMock(
        return_value=stripe.checkout.Session.construct_from(
            {
                "id": "cs_pack",
                "livemode": False,
                "url": "https://example.com/pay",
                "customer": "cus_pack",
                "currency": "usd",
                "amount_total": 1999,
            },
            None,
        )
    )
    monkeypatch.setattr(stripe.Customer, "create_async", customer)
    monkeypatch.setattr(stripe.checkout.Session, "create_async", create)
    operation_id = uuid4()
    for _ in range(2):
        url = await account.checkout(
            product_id=PACK,
            price_id=models.PriceID.DEFAULT,
            success_url="https://example.com/success",
            cancel_url="https://example.com/cancel",
            operation_id=operation_id,
        )
        assert url == "https://example.com/pay"
    customer.assert_awaited_once()
    args = create.call_args.kwargs
    assert args["mode"] == "payment"
    assert args["customer"] == "cus_pack"
    assert args["client_reference_id"] == str(user.id)
    assert args["line_items"] == [{"price": "price_pack", "quantity": 1}]
    assert args["idempotency_key"] == f"checkout-{user.id}-{operation_id}"
    assert not args["allow_promotion_codes"]
    assert await account.balance() == 0

    session: dict[str, Any] = {
        "object": "checkout.session",
        "id": "cs_pack",
        "mode": "payment",
        "customer": "cus_pack",
        "client_reference_id": str(user.id),
        "metadata": args["metadata"],
        "status": "complete",
        "payment_status": "paid",
        "payment_intent": "pi_pack",
        "amount_total": 1999,
        "currency": "usd",
        "automatic_tax": {"enabled": False},
        "created": 1,
        "expires_at": 2,
        "custom_fields": [],
        "custom_text": {},
        "livemode": False,
        "payment_method_types": ["card"],
        "shipping_options": [],
    }
    price = build_one_time_price(
        price_id="price_pack", product_id="prod_pack", unit_amount=1999
    )
    item = {
        "id": "li_pack",
        "object": "item",
        "amount_discount": 0,
        "amount_subtotal": 1999,
        "amount_tax": 0,
        "amount_total": 1999,
        "currency": "usd",
        "price": price.model_dump(mode="json"),
        "quantity": 1,
    }
    session["line_items"] = {
        "object": "list",
        "data": [item],
        "has_more": False,
        "url": "/v1/checkout/sessions/cs_pack/line_items",
    }
    return account, session


async def test_checkout_payment_and_replay(
    purchase: tuple[Prepaid, dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    account, paid = purchase
    db_connection, config = account.db, account.config
    [mapping] = await db_connection.exec(select(models.ProductPrice))
    assert isinstance(mapping, models.ProductPrice)
    # Change both the live price mapping and the allocation before payment.
    mapping.stripe_price_id = "price_new"
    await db_connection.update([mapping])
    pack = next(product for product in config.BILLING_PRODUCTS if product.id == PACK)
    assert isinstance(pack, models.LicensedProduct)
    monkeypatch.setattr(pack.entitlements[0], "quantity", 500)
    monkeypatch.setattr(pack.prices[0], "cost", 4999)
    items = stripe.ListObject.construct_from(paid.pop("line_items"), None)
    fetch = AsyncMock(return_value=items)
    monkeypatch.setattr(stripe.checkout.Session, "list_line_items_async", fetch)
    session = {**paid, "payment_status": "unpaid"}
    with pytest.raises(HTTPException) as exc:
        await deliver(account, obj=session, secret=b"wrong")
    assert exc.value.status_code == 400
    await deliver(account, obj=session)
    assert await account.balance() == 0
    # Pause one worker before it writes its unpaid projection.
    early = await load_materialization_context(
        MaterializeSubscriptionsRequest(stripe_customer_id="cus_pack"),
        config,
        db_connection,
    )
    stale_state = await build_materialized_subscription_state(early)
    await deliver(account, "checkout.session.async_payment_succeeded", paid)
    fetch.assert_awaited_once()
    assert await account.balance() == 50
    await persist_materialized_subscription_state(stale_state, config, db_connection)
    assert await account.balance() == 50
    async with account.usage() as debit:
        debit(7)
    await deliver(account, "checkout.session.async_payment_succeeded", paid)
    await deliver(account, obj=session)
    await MaterializeSubscriptions().run(stripe_customer_id="cus_pack")
    assert await account.balance() == 43
    [receipt] = await db_connection.exec(select(models.Payment))
    assert receipt.paid_amount == 1999
    [grant] = await db_connection.exec(select(models.ResourceAccess))
    assert grant.prepaid_units == {METER: 50}


async def test_prepaid_replay_rejects_another_account(
    purchase: tuple[Prepaid, dict[str, Any]],
) -> None:
    account, session = purchase
    await deliver(account, obj=session)
    context = await load_materialization_context(
        MaterializeSubscriptionsRequest(stripe_customer_id="cus_pack"),
        account.config,
        account.db,
    )
    context.user_id = uuid4()
    with pytest.raises(ValueError, match="Prepaid checkout account mismatch"):
        await build_materialized_subscription_state(context)


async def test_paid_checkout_recovers_from_stripe_and_survives_concurrent_delivery(
    purchase: tuple[Prepaid, dict[str, Any]],
    config: models.AppConfig,
) -> None:
    account, session = purchase
    session["customer"] = build_customer_payload(
        customer_id="cus_pack", user_id=account.user.id
    )
    await account.db.exec(delete(models.StripeObject))
    await account.db.exec(delete(models.ProductPrice))

    async def notify() -> None:
        async with new_database_session(config) as db:
            await deliver(Prepaid(account.config, db, account.user, METER), obj=session)

    await asyncio.gather(notify(), notify())
    assert await account.balance() == 50
    assert len(await account.db.exec(select(models.Payment))) == 1
    assert len(await account.db.exec(select(models.ResourceAccess))) == 1


@pytest.mark.parametrize(
    "field,value",
    [
        ("customer", "cus_other"),
        ("client_reference_id", str(uuid4())),
        ("currency", "eur"),
        ("amount_total", 1),
        ("payment_intent", None),
        ("payment_intent", ""),
        ("subscription", "sub_other"),
        ("mode", "setup"),
        ("status", "open"),
        ("metadata", {}),
        ("units", 500),
        ("price", {"id": "price_other"}),
        ("price", {"unit_amount": 1}),
        ("price", {"currency": "eur"}),
        ("item", {"quantity": 2}),
        ("item", {"quantity": 0}),
        ("item", {"quantity": None}),
        ("item", {"amount_total": 1}),
        ("item", {"amount_subtotal": 1}),
        ("item", {"currency": "eur"}),
        ("extra_item", True),
    ],
)
async def test_checkout_rejects_mismatch_before_replacing_snapshot(
    purchase: tuple[Prepaid, dict[str, Any]], field: str, value: object
) -> None:
    account, session = purchase
    items = session["line_items"]["data"]
    if field == "units":
        metadata = session["metadata"]
        terms = json.loads(metadata[PREPAID_TERMS_KEY])
        metadata[PREPAID_TERMS_KEY] = json.dumps({**terms, "units": value})
    elif field == "extra_item":
        items.append({**items[0], "id": "li_other"})
    elif field in ("price", "item"):
        target = items[0]["price"] if field == "price" else items[0]
        target.update(value)
    else:
        session[field] = value
    payload = Session.model_validate(session)
    with pytest.raises(ValueError, match="[Pp]repaid"):
        await upsert_stripe_object_snapshot(
            object_type="checkout.session",
            object_payload=payload,
            livemode=False,
            latest_event_created_at=None,
            config=account.config,
            db_connection=account.db,
        )
    [snapshot] = await account.db.exec(select(models.StripeObject))
    assert snapshot.checkout_session is None
    assert await account.balance() == 0


async def setup(
    account: Prepaid, threshold: int = 10, product: models.ProductID = PACK
) -> str:
    return await account.setup_refill(
        product_id=product,
        price_id=models.PriceID.DEFAULT,
        threshold=threshold,
        terms="Save my card and charge $19.99 for each refill of 50 items.",
        success_url="https://example.com/success",
        cancel_url="https://example.com/cancel",
    )


async def refill_status(account: Prepaid) -> AutoRefill:
    status = await account.refill_status()
    assert status is not None
    return status


@pytest.mark.parametrize(
    "target, field, value, error",
    [
        ("session", "mode", "payment", "checkout session"),
        ("session", "status", "open", "checkout session"),
        ("session", "client_reference_id", "other", "checkout account"),
        ("session", "customer", "cus_wrong", "checkout account"),
        ("intent", "usage", "on_session", "authorization"),
        ("intent", "payment_method", None, "payment method"),
    ],
)
async def test_refill_setup_requires_off_session_authorization(
    account: Prepaid,
    payments: StripeMocks,
    target: str,
    field: str,
    value: str | None,
    error: str,
) -> None:
    await setup(account)
    session = payments.setup.return_value
    obj = session if target == "session" else session.setup_intent
    obj[field] = value
    with pytest.raises(ValueError, match=f"Invalid auto-refill {error}"):
        await deliver(account)
    assert not (await refill_status(account)).enabled
    payments.create.assert_not_awaited()


async def test_opt_in_threshold_and_replay(
    account: Prepaid,
    user: models.User,
    db_connection: DBConnection,
    payments: StripeMocks,
) -> None:
    await db_connection.insert([grant(user)])
    for threshold in (0, -1, 51, True):
        with pytest.raises(ValueError):
            await setup(account, threshold)
    with pytest.raises(ValueError):
        await setup(account, product=models.ProductID.SUBSCRIPTION_GOLD)
    payments.setup.assert_not_awaited()
    assert await setup(account) == "https://example.com/card"
    assert payments.setup.await_args.kwargs["metadata"]["currency"] == "usd"
    assert not (await refill_status(account)).enabled
    with pytest.raises(HTTPException) as exc:
        await deliver(account, secret=b"wrong")
    assert exc.value.status_code == 400
    session = payments.setup.return_value
    session.setup_intent.customer = "cus_wrong"
    with pytest.raises(ValueError, match="Invalid auto-refill"):
        await deliver(account)
    session.setup_intent.customer = "cus_1"
    await deliver(account)
    assert (await refill_status(account)).enabled
    with pytest.raises(ValueError, match="already active"):
        await setup(account)
    payments.setup.assert_awaited_once()
    async with account.usage() as debit:
        debit(40)
    payments.create.assert_not_awaited()
    async with account.usage() as debit:
        debit(1)
    payments.create.assert_awaited_once_with(
        amount=1999,
        currency="usd",
        customer="cus_1",
        payment_method="pm_1",
        payment_method_types=["card"],
        api_key=account.config.STRIPE_API_KEY,
    )
    payments.confirm.assert_awaited_once_with(
        "pi_1",
        payment_method="pm_1",
        off_session=True,
        error_on_requires_action=True,
        idempotency_key="refill-pi_1",
        api_key=account.config.STRIPE_API_KEY,
    )
    await deliver(account, "payment_intent.succeeded", intent("succeeded").to_dict())
    assert await account.balance() == 59
    await account.disable_refill()
    await deliver(account)
    assert not (await refill_status(account)).enabled
    await persist_materialized_subscription_state(
        MaterializedSubscriptionState(stripe_customer_id="cus_1", user_id=user.id),
        account.config,
        db_connection,
    )
    assert await account.balance() == 59


async def test_pending_payment_and_concurrent_notifications(
    account: Prepaid, config: models.AppConfig, user: models.User, payments: StripeMocks
) -> None:
    await setup(account)
    payments.confirm.return_value = intent("processing")
    await deliver(account)
    await account.check_refill()
    assert (await refill_status(account)).pending_intent_id == "pi_1"
    assert await account.balance() == 0
    wrong = intent("succeeded")
    wrong.amount_received = 1
    with pytest.raises(ValueError, match="amount"):
        await deliver(
            account,
            "payment_intent.succeeded",
            wrong.to_dict(),
            event_id="evt_bad_amount",
        )
    await account.disable_refill()

    async def notify() -> None:
        async with new_database_session(config) as db:
            await deliver(
                Prepaid(account.config, db, user, METER),
                "payment_intent.succeeded",
                intent("succeeded").to_dict(),
            )

    await asyncio.gather(notify(), notify())
    assert await account.balance() == 50
    assert not (await refill_status(account)).enabled
    payments.create.assert_awaited_once()


async def test_decline_stops_refills(account: Prepaid, payments: StripeMocks) -> None:
    await setup(account)
    payments.confirm.side_effect = stripe.APIConnectionError("timeout")
    payments.retrieve.return_value = intent("requires_payment_method")
    await deliver(account)
    await deliver(account)
    status = await refill_status(account)
    assert status.failed and not status.enabled and not status.pending_intent_id
    assert await account.balance() == 0
    payments.create.assert_awaited_once()


async def test_lost_confirmation_reconciles_the_same_payment(
    account: Prepaid, payments: StripeMocks
) -> None:
    await setup(account)
    payments.confirm.side_effect = stripe.APIConnectionError("timeout")
    payments.retrieve.side_effect = [
        stripe.APIConnectionError("offline"),
        intent("requires_confirmation"),
    ]
    with pytest.raises(stripe.APIConnectionError):
        await deliver(account)
    assert (await refill_status(account)).pending_intent_id == "pi_1"
    await account.check_refill()
    payments.confirm.side_effect = None
    await account.reconcile_refill()
    assert await account.balance() == 50
    payments.create.assert_awaited_once()
    calls = payments.confirm.await_args_list
    assert len(calls) == 2 and calls[0] == calls[1]
    assert calls[0].kwargs["idempotency_key"] == "refill-pi_1"


async def test_concurrent_refills_and_rollback(
    account: Prepaid,
    config: models.AppConfig,
    user: models.User,
    db_connection: DBConnection,
    payments: StripeMocks,
) -> None:
    await db_connection.insert([grant(user)])
    await setup(account)
    await deliver(account)
    with pytest.raises(ValueError):
        async with account.usage() as debit:
            debit(50)
            raise ValueError("abort")
    payments.create.assert_not_awaited()
    await db_connection.delete(await db_connection.exec(select(models.ResourceAccess)))

    async def check() -> None:
        async with new_database_session(config) as db:
            await Prepaid(account.config, db, user, METER).check_refill()

    await asyncio.gather(check(), check(), check())
    payments.create.assert_awaited_once()
    assert await account.balance() == 50


@action
async def bill_completed_job(user_id: str, job_id: str) -> str:
    active_config = get_config()
    assert isinstance(active_config, models.AppConfig)
    config = refill_config(active_config)
    # A fixed mock ID could hide a second charge behind the unique receipt index.
    created = intent("requires_confirmation", f"pi_{uuid4().hex}")
    paid = intent("succeeded", created.id)
    with (
        patch.object(
            stripe.PaymentIntent, "create_async", AsyncMock(return_value=created)
        ),
        patch.object(
            stripe.PaymentIntent, "confirm_async", AsyncMock(return_value=paid)
        ),
    ):
        async with new_database_session(config) as db:
            user = await db.get(models.User, UUID(user_id))
            assert user is not None
            credits = Prepaid(config, db, user, METER)
            try:
                async with credits.usage(operation_id=UUID(job_id)) as debit:
                    debit(50)
            except UsageAlreadyRecorded:
                return "already recorded"
    # Only the retry can finish the action successfully.
    raise RuntimeError("Lost acknowledgement after commit")


@workflow
class BillCompletedJob(Workflow):
    async def run(self, user_id: str, job_id: str) -> str:
        return await self.run_action(
            bill_completed_job(user_id, job_id),
            retry=RetryPolicy(attempts=2, backoff_seconds=0.01),
        )


async def test_workflow_retry_after_commit_charges_once(
    account: Prepaid, user: models.User, db_connection: DBConnection
) -> None:
    await db_connection.insert([grant(user)])
    await setup(account)
    await deliver(account)
    result = await BillCompletedJob().run(user_id=str(user.id), job_id=str(uuid4()))
    assert result == "already recorded"

    [usage] = await db_connection.exec(select(models.MeteredUsage))
    [receipt] = await db_connection.exec(select(models.RefillPayment))
    assert (usage.metered_usage, receipt.units, receipt.amount) == (50, 50, 1999)
    assert await account.balance() == 50


async def test_concurrent_replay_skips_work_even_after_exhaustion(
    account: Prepaid,
    user: models.User,
    db_connection: DBConnection,
    config: models.AppConfig,
) -> None:
    await db_connection.insert([grant(user)])
    key = uuid4()

    async def spend() -> int:
        async with new_database_session(config) as db:
            try:
                async with Prepaid(account.config, db, user, METER).usage(
                    operation_id=key
                ) as debit:
                    return debit(25)
            except UsageAlreadyRecorded:
                return 0

    assert sorted(await asyncio.gather(spend(), spend())) == [0, 25]
    async with account.usage(operation_id=uuid4()) as debit:
        debit(25)
    assert await account.balance() == 0
    assert await spend() == 0


async def test_prepaid_claim_rolls_back_and_is_scoped_to_user(
    account: Prepaid, user: models.User, db_connection: DBConnection
) -> None:
    key = uuid4()
    with pytest.raises(ResourceExhausted):
        async with account.usage(operation_id=key):
            pytest.fail("Insufficient funds")

    other = models.User(email="other@example.com", hashed_password="testing")
    await db_connection.insert([other])
    await db_connection.insert([grant(user), grant(other)])
    with pytest.raises(RuntimeError, match="aborted"):
        async with account.usage(operation_id=key) as debit:
            debit(10)
            raise RuntimeError("aborted")

    for owner in (user, other):
        credits = Prepaid(account.config, db_connection, owner, METER)
        async with credits.usage(operation_id=key) as debit:
            debit(10)
        assert await credits.balance() == 40


async def test_keyed_usage_requires_storage(
    account: Prepaid,
    user: models.User,
    db_connection: DBConnection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await db_connection.insert([grant(user)])
    monkeypatch.setattr(account.config.BILLING_MODELS, "USAGE_OPERATION", None)
    with pytest.raises(ValueError, match="USAGE_OPERATION"):
        async with account.usage(operation_id=uuid4()):
            pytest.fail("Cannot accept a retry key without a durable table")
    assert await account.balance() == 50


async def test_refill_worker_crash_after_payment_before_receipt(
    account: Prepaid,
    db_connection: DBConnection,
    config: models.AppConfig,
    payments: StripeMocks,
) -> None:
    await setup(account)
    with patch.object(Prepaid, "_settle", side_effect=RuntimeError("worker stopped")):
        with pytest.raises(RuntimeError, match="worker stopped"):
            await deliver(account)
    assert (await refill_status(account)).pending_intent_id == "pi_1"
    paid = intent("succeeded")
    payments.retrieve.return_value = paid
    async with new_database_session(config) as db:
        other = Prepaid(account.config, db, account.user, METER)
        await asyncio.gather(
            account.reconcile_refill(),
            deliver(other, "payment_intent.succeeded", paid.to_dict()),
        )
    await account.check_refill()
    payments.create.assert_awaited_once()
    payments.confirm.assert_awaited_once()
    assert len(await db_connection.exec(select(models.RefillPayment))) == 1
    assert await account.balance() == 50


async def interrupt_confirmation(account: Prepaid, payments: StripeMocks) -> None:
    await setup(account)
    payments.confirm.side_effect = RuntimeError("worker stopped")
    with pytest.raises(RuntimeError, match="worker stopped"):
        await deliver(account)
    assert (await refill_status(account)).pending_intent_id == "pi_1"
    payments.confirm.side_effect = None


@pytest.mark.parametrize(
    "override",
    [
        {"customer": "cus_wrong"},
        {"amount": 2000},
        {"currency": "eur"},
        {"payment_method": "pm_other"},
    ],
)
async def test_reconciliation_rejects_changed_payment_before_confirmation(
    account: Prepaid, payments: StripeMocks, override: dict[str, str | int]
) -> None:
    await interrupt_confirmation(account, payments)
    payments.retrieve.return_value = stripe.PaymentIntent.construct_from(
        {**intent("requires_confirmation").to_dict(), **override}, None
    )
    with pytest.raises(ValueError, match="Refill payment mismatch"):
        await account.reconcile_refill()
    payments.confirm.assert_awaited_once()
    assert (await refill_status(account)).pending_intent_id == "pi_1"
    assert await account.balance() == 0


async def test_disable_during_reconciliation_cancels_unconfirmed_payment(
    account: Prepaid, config: models.AppConfig, payments: StripeMocks
) -> None:
    await interrupt_confirmation(account, payments)

    async def disable_while_retrieving(
        intent_id: str, *, api_key: str
    ) -> stripe.PaymentIntent:
        async with new_database_session(config) as db:
            await Prepaid(account.config, db, account.user, METER).disable_refill()
        return intent("requires_confirmation", intent_id)

    payments.retrieve.side_effect = disable_while_retrieving
    await account.reconcile_refill()

    payments.confirm.assert_awaited_once()
    payments.cancel.assert_awaited_once_with(
        "pi_1", api_key=account.config.STRIPE_API_KEY
    )
    status = await refill_status(account)
    assert not status.enabled and status.pending_intent_id is None
    assert await account.db.exec(select(models.RefillPayment)) == []


@pytest.mark.parametrize("first_paid", [False, True])
async def test_first_checkout_writers_serialize_before_replacing_a_paid_session(
    purchase: tuple[Prepaid, dict[str, Any]], config: models.AppConfig, first_paid: bool
) -> None:
    account, session = purchase
    db = account.db
    await db.exec(delete(models.StripeObject))

    async def write(conn: DBConnection, paid: bool) -> None:
        payload = Session.model_validate(
            {**session, "payment_status": "paid" if paid else "unpaid"}
        )
        await upsert_stripe_object_snapshot(
            object_type="checkout.session",
            object_payload=payload,
            livemode=False,
            latest_event_created_at=datetime(2026, 1, 1, tzinfo=UTC),
            config=account.config,
            db_connection=conn,
        )

    async with (
        new_database_session(config) as other,
        asyncio.timeout(10),
        asyncio.TaskGroup() as tasks,
    ):
        async with db.transaction():
            await write(db, first_paid)
            tasks.create_task(write(other, not first_paid))
            # Commit only once PostgreSQL confirms the other writer has reached the conflict.
            while not await db.conn.fetchval(
                "SELECT pg_backend_pid() = ANY(pg_blocking_pids($1))",
                other.conn.get_server_pid(),
            ):
                await asyncio.sleep(0)
    await MaterializeSubscriptions().run(stripe_customer_id="cus_pack")
    assert await account.balance() == 50
    assert len(await db.exec(select(models.Payment))) == 1
    [resource] = await db.exec(select(models.ResourceAccess))
    assert resource.prepaid_units == {METER: 50}


async def test_refill_outage_after_committed_debit(
    account: Prepaid, payments: StripeMocks, user: models.User
) -> None:
    await account.db.insert([grant(user)])
    await setup(account)
    await deliver(account)
    key = uuid4()
    payments.create.side_effect = stripe.APIConnectionError("offline")
    async with account.usage(operation_id=key) as debit:
        debit(50)
    assert await account.balance() == 0
    assert not (await refill_status(account)).pending_intent_id
    with pytest.raises(UsageAlreadyRecorded):
        async with account.usage(operation_id=key):
            pytest.fail("work repeated")
    payments.create.assert_awaited_once()
    payments.create.side_effect = None
    await account.check_refill()
    await account.check_refill()
    payments.confirm.assert_awaited_once()
    assert await account.balance() == 50
    assert len(await account.db.exec(select(models.RefillPayment))) == 1
    assert len(await account.db.exec(select(models.UsageOperation))) == 1


@pytest.mark.parametrize(
    "change, error",
    [
        ("bundle", "single-meter"),
        ("wrong_meter", "positive credit allocation"),
        ("empty", "positive credit allocation"),
        ("free", "positive pack price"),
    ],
)
async def test_invalid_pack_cannot_authorize_refills(
    account: Prepaid,
    payments: StripeMocks,
    change: str,
    error: str,
) -> None:
    pack = models.BILLING_PRODUCTS[1].model_copy(deep=True)
    match change:
        case "bundle":
            pack.entitlements.append(
                models.CountDownMeteredAllocation(
                    asset=models.MeteredID.STORAGE, quantity=1
                )
            )
        case "wrong_meter":
            pack.entitlements[0].asset = models.MeteredID.STORAGE
        case "empty":
            pack.entitlements[0].quantity = 0
        case "free":
            pack.prices[0].cost = 0
    config = account.config.model_copy(update={"BILLING_PRODUCTS": [pack]})
    with pytest.raises(ValueError, match=error):
        await setup(Prepaid(config, account.db, account.user, METER))
    payments.setup.assert_not_awaited()
    assert await account.refill_status() is None


async def test_checkout_requires_configuration_and_authentication(
    account: Prepaid, config: models.AppConfig, payments: StripeMocks
) -> None:
    from mountaineer_billing.models import UserBillingMixin

    disabled = Prepaid(config, account.db, account.user, METER)
    anonymous = Prepaid(account.config, account.db, UserBillingMixin(), METER)
    for invalid, message in [
        (disabled, "not configured"),
        (anonymous, "authenticated user"),
    ]:
        with pytest.raises(ValueError, match=message):
            await invalid.checkout(
                product_id=PACK,
                price_id=models.PriceID.DEFAULT,
                success_url="https://ok",
                cancel_url="https://cancel",
            )
        with pytest.raises(ValueError, match=message):
            await setup(invalid)
    payments.setup.assert_not_awaited()


async def test_only_the_latest_successfully_created_setup_link_can_activate(
    account: Prepaid,
    payments: StripeMocks,
) -> None:
    await setup(account)
    session = payments.setup.return_value
    session.id = "cs_replacement"
    session.url = None
    with pytest.raises(ValueError, match="Missing Stripe setup URL"):
        await setup(account)
    assert (await refill_status(account)).setup_session_id == "cs_1"

    session.url = "https://example.com/replace"
    assert await setup(account) == session.url
    await deliver(account)
    status = await refill_status(account)
    assert status.setup_session_id == "cs_replacement" and not status.enabled
    payments.create.assert_not_awaited()


async def test_setup_disabled_while_stripe_responds_cannot_activate(
    account: Prepaid, payments: StripeMocks, monkeypatch: pytest.MonkeyPatch
) -> None:
    await setup(account)

    async def retrieve(*args: object, **kwargs: object) -> stripe.checkout.Session:
        await account.disable_refill()
        return payments.setup.return_value

    monkeypatch.setattr(stripe.checkout.Session, "retrieve_async", retrieve)
    await deliver(account)
    assert not (await refill_status(account)).enabled
    payments.create.assert_not_awaited()


async def test_unlinked_customer_cannot_activate_or_start_another_refill(
    account: Prepaid,
    user: models.User,
    payments: StripeMocks,
) -> None:
    await account.db.insert([grant(user)])
    await setup(account)
    await deliver(account)
    user.stripe_customer_id = None
    await account.db.update([user])
    with pytest.raises(ValueError, match="Unknown refill customer"):
        await deliver(account)
    await account.db.exec(
        delete(models.ResourceAccess).where(models.ResourceAccess.user_id == user.id)
    )
    with pytest.raises(ValueError, match="Missing Stripe customer"):
        await account.check_refill()
    payments.create.assert_not_awaited()


@pytest.mark.parametrize("status", ["requires_confirmation", "succeeded"])
async def test_webhook_settling_during_reconciliation_is_final(
    account: Prepaid,
    payments: StripeMocks,
    status: str,
) -> None:
    await interrupt_confirmation(account, payments)
    await deliver(account, "customer.updated", {"object": "customer", "id": "cus_1"})
    with pytest.raises(ValueError, match="Expected a payment intent"):
        await deliver(
            account,
            "payment_intent.succeeded",
            {"object": "charge", "id": "pi_1"},
            event_id="evt_invalid",
        )
    assert await account.balance() == 0

    async def settle_while_retrieving(
        intent_id: str, *, api_key: str
    ) -> stripe.PaymentIntent:
        await deliver(
            account,
            "payment_intent.succeeded",
            intent("succeeded", intent_id).to_dict(),
        )
        return intent(status, intent_id)

    payments.retrieve.side_effect = settle_while_retrieving
    await account.reconcile_refill()
    await account.reconcile_refill()
    payments.retrieve.assert_awaited_once()
    payments.confirm.assert_awaited_once()
    assert (await refill_status(account)).pending_intent_id is None
    assert await account.balance() == 50
    [receipt] = await account.db.exec(select(models.RefillPayment))
    assert receipt.stripe_payment_intent_id == "pi_1"
