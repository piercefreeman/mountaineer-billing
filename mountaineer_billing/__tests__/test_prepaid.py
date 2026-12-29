import asyncio
import hmac
import json
import time
from unittest.mock import AsyncMock

import pytest
import stripe
from fastapi import Request
from iceaxe import select

from mountaineer_billing import BillingDependencies, Prepaid, ResourceExhausted
from mountaineer_billing.__tests__ import conf_models as models
from mountaineer_billing.daemons.materialize_subscriptions import (
    MaterializedSubscriptionState,
    persist_materialized_subscription_state,
)
from mountaineer_billing.dependencies.metered import new_database_session
from mountaineer_billing.webhook import stripe_webhook

pytestmark = pytest.mark.asyncio
METER = models.MeteredID.ITEM_GENERATION
PACK = models.ProductID.ONEOFF_50_ITEMS


def grant(user):
    return models.ResourceAccess(
        user_id=user.id, product_id=PACK, is_perpetual=True, started_datetime=None
    )


async def test_prepaid_usage(config, db_connection, user):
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


async def test_concurrent_spending(config, db_connection, user):
    await db_connection.insert([grant(user)])

    async def spend():
        async with new_database_session(config) as db:
            try:
                async with Prepaid(config, db, user, METER).usage() as debit:
                    await asyncio.sleep(0.05)
                    return debit(50)
            except ResourceExhausted:
                return 0

    assert sorted(await asyncio.gather(spend(), spend())) == [0, 50]


@pytest.fixture
def account(config, db_connection, user, monkeypatch):
    cfg = config.model_copy(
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
    monkeypatch.setattr(
        stripe.checkout.Session, "create_async", AsyncMock(return_value=session)
    )
    monkeypatch.setattr(
        stripe.checkout.Session, "retrieve_async", AsyncMock(return_value=session)
    )
    monkeypatch.setattr(
        stripe.PaymentIntent,
        "create_async",
        AsyncMock(return_value=intent("requires_confirmation")),
    )
    monkeypatch.setattr(
        stripe.PaymentIntent,
        "confirm_async",
        AsyncMock(return_value=intent("succeeded")),
    )
    return Prepaid(cfg, db_connection, user, METER)


def intent(status):
    return stripe.PaymentIntent.construct_from(
        {
            "id": "pi_1",
            "object": "payment_intent",
            "amount": 1999,
            "currency": "usd",
            "customer": "cus_1",
            "amount_received": 1999 if status == "succeeded" else 0,
            "status": status,
        },
        None,
    )


async def deliver(
    account, event_type="checkout.session.completed", obj=None, secret=b"secret"
):
    payload = json.dumps(
        {
            "object": "event",
            "type": event_type,
            "id": f"evt_{event_type}",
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


async def setup(account, threshold=10, product=PACK):
    return await account.setup_refill(
        product_id=product,
        price_id=models.PriceID.DEFAULT,
        threshold=threshold,
        terms="Save my card and charge $19.99 for each refill of 50 items.",
        success_url="https://example.com/success",
        cancel_url="https://example.com/cancel",
    )


async def test_opt_in_threshold_and_replay(account, user, db_connection):
    await db_connection.insert([grant(user)])
    for threshold in (0, -1, 51, 0.5):
        with pytest.raises(ValueError):
            await setup(account, threshold)
    with pytest.raises(ValueError):
        await setup(account, product=models.ProductID.SUBSCRIPTION_GOLD)
    stripe.checkout.Session.create_async.assert_not_awaited()
    assert await setup(account) == "https://example.com/card"
    assert not (await account.refill_status()).enabled
    with pytest.raises(stripe.SignatureVerificationError):
        await deliver(account, secret=b"wrong")
    session = stripe.checkout.Session.retrieve_async.return_value
    session.setup_intent.customer = "cus_wrong"
    with pytest.raises(ValueError, match="Invalid auto-refill"):
        await deliver(account)
    session.setup_intent.customer = "cus_1"
    await deliver(account)
    assert (await account.refill_status()).enabled
    async with account.usage() as debit:
        debit(40)
    stripe.PaymentIntent.create_async.assert_not_awaited()
    async with account.usage() as debit:
        debit(1)
    stripe.PaymentIntent.create_async.assert_awaited_once()
    args = stripe.PaymentIntent.create_async.await_args.kwargs
    assert (
        args["amount"],
        args["currency"],
        args["customer"],
        args["payment_method"],
    ) == (1999, "usd", "cus_1", "pm_1")
    assert stripe.PaymentIntent.confirm_async.await_args.kwargs["off_session"]
    await deliver(account, "payment_intent.succeeded", intent("succeeded").to_dict())
    assert await account.balance() == 59
    await account.disable_refill()
    await deliver(account)
    assert not (await account.refill_status()).enabled
    await persist_materialized_subscription_state(
        MaterializedSubscriptionState(stripe_customer_id="cus_1", user_id=user.id),
        account.config,
        db_connection,
    )
    assert await account.balance() == 59


async def test_pending_payment_and_concurrent_notifications(account, config, user):
    await setup(account)
    stripe.PaymentIntent.confirm_async.return_value = intent("processing")
    await deliver(account)
    await account.check_refill()
    assert (await account.refill_status()).pending_intent_id == "pi_1"
    assert await account.balance() == 0
    wrong = intent("succeeded")
    wrong.amount_received = 1
    with pytest.raises(ValueError, match="amount"):
        await deliver(account, "payment_intent.succeeded", wrong.to_dict())
    await account.disable_refill()

    async def notify():
        async with new_database_session(config) as db:
            await deliver(
                Prepaid(account.config, db, user, METER),
                "payment_intent.succeeded",
                intent("succeeded").to_dict(),
            )

    await asyncio.gather(notify(), notify())
    assert await account.balance() == 50
    assert not (await account.refill_status()).enabled
    stripe.PaymentIntent.create_async.assert_awaited_once()


async def test_decline_stops_refills(account, monkeypatch):
    await setup(account)
    stripe.PaymentIntent.confirm_async.side_effect = stripe.APIConnectionError(
        "timeout"
    )
    retrieve = AsyncMock(return_value=intent("requires_payment_method"))
    monkeypatch.setattr(stripe.PaymentIntent, "retrieve_async", retrieve)
    await deliver(account)
    await deliver(account)
    status = await account.refill_status()
    assert status.failed and not status.enabled and not status.pending_intent_id
    assert await account.balance() == 0
    stripe.PaymentIntent.create_async.assert_awaited_once()


async def test_lost_confirmation_reconciles_the_same_payment(account, monkeypatch):
    await setup(account)
    stripe.PaymentIntent.confirm_async.side_effect = stripe.APIConnectionError(
        "timeout"
    )
    retrieve = AsyncMock(
        side_effect=[
            stripe.APIConnectionError("offline"),
            intent("requires_confirmation"),
        ]
    )
    monkeypatch.setattr(stripe.PaymentIntent, "retrieve_async", retrieve)
    with pytest.raises(stripe.APIConnectionError):
        await deliver(account)
    assert (await account.refill_status()).pending_intent_id == "pi_1"
    await account.check_refill()
    stripe.PaymentIntent.confirm_async.side_effect = None
    await account.reconcile_refill()
    assert await account.balance() == 50
    stripe.PaymentIntent.create_async.assert_awaited_once()
    calls = stripe.PaymentIntent.confirm_async.await_args_list
    assert len(calls) == 2 and calls[0] == calls[1]
    assert calls[0].kwargs["idempotency_key"] == "refill-pi_1"


async def test_concurrent_refills_and_rollback(account, config, user, db_connection):
    await db_connection.insert([grant(user)])
    await setup(account)
    await deliver(account)
    with pytest.raises(ValueError):
        async with account.usage() as debit:
            debit(50)
            raise ValueError("abort")
    stripe.PaymentIntent.create_async.assert_not_awaited()
    await db_connection.delete(await db_connection.exec(select(models.ResourceAccess)))

    async def check():
        async with new_database_session(config) as db:
            await Prepaid(account.config, db, user, METER).check_refill()

    await asyncio.gather(check(), check(), check())
    stripe.PaymentIntent.create_async.assert_awaited_once()
    assert await account.balance() == 50
