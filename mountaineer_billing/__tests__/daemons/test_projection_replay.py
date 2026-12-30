from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from inspect import unwrap
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
import stripe
from freezegun import freeze_time
from iceaxe import DBConnection, select
from pydantic import BaseModel

from mountaineer_billing.__tests__ import conf_models as models
from mountaineer_billing.__tests__.daemons.payloads import (
    API_VERSION,
    build_active_subscription,
    build_invoice_payload,
    build_one_time_price,
    build_paid_session,
)
from mountaineer_billing.cli.sync_up import upsert_price_mapping
from mountaineer_billing.daemons.materialize_subscriptions import (
    MaterializedSubscriptionState,
    MaterializeSubscriptions,
    MaterializeSubscriptionsRequest,
    MaterializeSubscriptionsResponse,
    build_materialized_subscription_state,
    load_materialization_context,
    persist_materialized_subscription_state,
)
from mountaineer_billing.daemons.reload_stripe_object import (
    upsert_stripe_object_snapshot,
)
from mountaineer_billing.dependencies.allocation import (
    get_user_allocation_metered,
    get_user_resources,
)
from mountaineer_billing.dependencies.metered import record_metered_usage
from mountaineer_billing.dependencies.usage import get_user_metered_usage_cycle
from mountaineer_billing.enums import StripeStatus, SyncStatus
from mountaineer_billing.stripe.types import (
    VERSION_DISCRIMINATOR_FIELD,
    StripeSubscriptionAdapter,
)
from mountaineer_billing.stripe.v2026_03_25_dahlia.models import InvoiceModel
from mountaineer_billing.stripe.v2026_03_25_dahlia.models.checkout import Session

pytestmark = pytest.mark.asyncio
CUSTOMER = "cus_replay"
METER = models.MeteredID.ITEM_GENERATION
NOW = datetime(2026, 3, 29, 12, tzinfo=UTC)
EARLIER = NOW - timedelta(days=1)


@pytest_asyncio.fixture(autouse=True)
async def link_customer(user: models.User, db_connection: DBConnection) -> None:
    user.stripe_customer_id = CUSTOMER
    await db_connection.update([user])
    await db_connection.insert(
        [
            models.ProductPrice(
                product_id=models.ProductID.SUBSCRIPTION_GOLD,
                price_id=models.PriceID.DEFAULT,
                frequency=models.PriceBillingInterval.MONTH,
                stripe_price_id="price_plan",
            ),
            models.ProductPrice(
                product_id=models.ProductID.ONEOFF_50_ITEMS,
                price_id=models.PriceID.DEFAULT,
                frequency=models.PriceBillingInterval.ONETIME,
                stripe_price_id="price_pack",
            ),
        ]
    )


def subscription(
    status: str = "active",
    *,
    quantity: int | None = 1,
    version: str = API_VERSION,
    sub_id: str = "sub_test",
) -> BaseModel:
    raw = build_active_subscription(customer_id=CUSTOMER).model_dump(mode="json")
    raw.pop(VERSION_DISCRIMINATOR_FIELD)
    raw.update(
        id=sub_id,
        status=status,
        ended_at=int(EARLIER.timestamp()) if status == "canceled" else None,
        billing_cycle_anchor=int(datetime(2026, 1, 31, tzinfo=UTC).timestamp()),
    )
    price = build_one_time_price(
        price_id="price_plan", product_id="prod_plan", unit_amount=2999
    ).model_dump(mode="json")
    price.update(
        type="recurring",
        recurring=dict(interval="month", interval_count=1, usage_type="licensed"),
    )
    item = dict(
        id=f"si_{sub_id}",
        object="subscription_item",
        price=price,
        created=1,
        subscription=sub_id,
        quantity=quantity,
        metadata={},
        discounts=[],
    )
    raw["items"]["data"] = [item]
    period = item if version == API_VERSION else raw
    period.update(
        current_period_start=int(datetime(2026, 2, 28, tzinfo=UTC).timestamp()),
        current_period_end=int(datetime(2026, 3, 31, tzinfo=UTC).timestamp()),
    )
    payload = StripeSubscriptionAdapter.validate_python(raw, api_version=version)
    assert payload is not None
    return payload


def invoice(*amounts: int) -> InvoiceModel:
    template, _ = build_invoice_payload()
    raw = template.model_dump(mode="json")
    amounts = amounts or (1999,)
    total = sum(amounts)
    raw.update(
        customer=CUSTOMER,
        status="paid",
        amount_paid=total,
        amount_due=total,
        total=total,
        subtotal=total,
    )
    raw["lines"]["data"] = [
        dict(
            object="line_item",
            id=f"il_{index}",
            amount=amount,
            currency="usd",
            discountable=False,
            discounts=[],
            livemode=False,
            metadata={},
            period=dict(start=1, end=2),
            quantity=1,
            subtotal=amount,
            invoice="in_test",
            pricing=dict(
                type="price_details",
                unit_amount_decimal=str(amount),
                price_details=dict(price="price_pack", product="prod_pack"),
            ),
        )
        for index, amount in enumerate(amounts)
    ]
    return InvoiceModel.model_validate(raw)


def checkout(*, discount: int = 0, invoice_id: str | None = None) -> Session:
    return Session.model_validate(
        build_paid_session(
            customer_id=CUSTOMER, discount=discount, invoice_id=invoice_id
        )
    )


async def save(
    db: DBConnection, config: models.AppConfig, payload: BaseModel, when: datetime = NOW
) -> None:
    await upsert_stripe_object_snapshot(
        object_type=payload.model_dump(mode="json")["object"],
        object_payload=payload,
        livemode=False,
        latest_event_created_at=when,
        config=config,
        db_connection=db,
    )


async def build(
    db: DBConnection, config: models.AppConfig
) -> MaterializedSubscriptionState:
    req = MaterializeSubscriptionsRequest(stripe_customer_id=CUSTOMER)
    return await build_materialized_subscription_state(
        await load_materialization_context(req, config, db)
    )


async def rebuild(db: DBConnection, config: models.AppConfig) -> None:
    await persist_materialized_subscription_state(await build(db, config), config, db)


async def test_materialization_replays_without_duplicating_a_pack_or_subscription(
    db_connection: DBConnection,
    config: models.AppConfig,
    user: models.User,
) -> None:
    await save(db_connection, config, checkout())
    await save(db_connection, config, subscription())
    workflow = MaterializeSubscriptions()
    for run in (MaterializeSubscriptions.run, unwrap(MaterializeSubscriptions.run)):
        response = await run(
            workflow, stripe_customer_id=CUSTOMER, internal_user_id=user.id
        )
        assert response == MaterializeSubscriptionsResponse(
            stripe_customer_id=CUSTOMER,
            user_id=user.id,
            checkout_session_count=1,
            subscription_count=1,
            resource_access_count=2,
            payment_count=1,
        )
        [session] = await db_connection.exec(select(models.CheckoutSession))
        assert session.stripe_checkout_session_id == "cs_test"
        assert session.stripe_payment_intent_id == "pi_1"
        assert session.stripe_customer_id == CUSTOMER
        [plan] = await db_connection.exec(select(models.Subscription))
        assert plan.stripe_subscription_id == "sub_test"
        assert plan.stripe_status == StripeStatus.ACTIVE
        grants = await db_connection.exec(select(models.ResourceAccess))
        assert sorted(
            (g.product_id, g.stripe_price_id, g.is_perpetual) for g in grants
        ) == [
            (models.ProductID.ONEOFF_50_ITEMS, "price_pack", True),
            (models.ProductID.SUBSCRIPTION_GOLD, "price_plan", False),
        ]
        [payment] = await db_connection.exec(select(models.Payment))
        assert payment.paid_amount == 1999
        assert payment.stripe_customer_id == CUSTOMER
        assert payment.stripe_price_id == "price_pack"
        [state] = await db_connection.exec(select(models.BillingProjectionState))
        assert state.projection_status == SyncStatus.CLEAN
        assert state.stripe_customer_id == CUSTOMER


async def test_rebuild_preserves_another_customers_rows_and_manual_grants(
    db_connection: DBConnection,
    config: models.AppConfig,
    other_user: models.User,
) -> None:
    await save(db_connection, config, checkout())
    await save(db_connection, config, subscription())
    await rebuild(db_connection, config)
    manual = models.ResourceAccess(
        user_id=other_user.id,
        product_id=models.ProductID.ONEOFF_50_ITEMS,
        is_perpetual=True,
        started_datetime=None,
    )
    await db_connection.insert([manual])
    [session] = await db_connection.exec(select(models.CheckoutSession))
    [plan] = await db_connection.exec(select(models.Subscription))
    [payment] = await db_connection.exec(select(models.Payment))
    grants = await db_connection.exec(select(models.ResourceAccess))
    assert len(grants) == 3

    # This customer has no Stripe history. Rebuilding them should replace nothing.
    await persist_materialized_subscription_state(
        MaterializedSubscriptionState(
            user_id=other_user.id, stripe_customer_id="cus_other"
        ),
        config,
        db_connection,
    )
    assert await db_connection.exec(select(models.CheckoutSession)) == [session]
    assert await db_connection.exec(select(models.Subscription)) == [plan]
    assert await db_connection.exec(select(models.Payment)) == [payment]
    remaining = await db_connection.exec(select(models.ResourceAccess))
    assert {g.id: g for g in remaining} == {g.id: g for g in grants}
    [linked] = await db_connection.exec(
        select(models.User).where(models.User.id == other_user.id)
    )
    assert linked.stripe_customer_id == "cus_other"


@pytest.mark.parametrize("arrival", ["older_active", "active_first", "canceled_first"])
async def test_cancellation_wins_against_late_or_conflicting_active_events(
    db_connection: DBConnection,
    config: models.AppConfig,
    user: models.User,
    monkeypatch: pytest.MonkeyPatch,
    arrival: str,
) -> None:
    active, canceled = subscription(), subscription("canceled")
    lookup = AsyncMock(
        return_value=stripe.Subscription.construct_from(
            canceled.model_dump(mode="json"), None
        )
    )
    monkeypatch.setattr(stripe.Subscription, "retrieve_async", lookup)
    first, second = (
        (active, canceled) if arrival == "active_first" else (canceled, active)
    )
    await save(db_connection, config, first)
    await save(
        db_connection, config, second, EARLIER if arrival == "older_active" else NOW
    )
    await rebuild(db_connection, config)
    [plan] = await db_connection.exec(select(models.Subscription))
    [snapshot] = await db_connection.exec(select(models.StripeObject))
    assert plan.stripe_status == StripeStatus.CANCELED
    assert snapshot.latest_event_created_at == NOW
    assert await get_user_resources(config, db_connection, user) == []
    assert lookup.await_count == int(arrival != "older_active")


@pytest.mark.parametrize("change", ["cancellation", "invoice"])
async def test_stale_worker_cannot_replace_a_newer_projection(
    db_connection: DBConnection, config: models.AppConfig, change: str
) -> None:
    await save(db_connection, config, subscription(), EARLIER)
    stale = await build(db_connection, config)
    await save(
        db_connection,
        config,
        subscription("canceled") if change == "cancellation" else invoice(),
    )
    await rebuild(db_connection, config)
    await persist_materialized_subscription_state(stale, config, db_connection)
    [plan] = await db_connection.exec(select(models.Subscription))
    [state] = await db_connection.exec(select(models.BillingProjectionState))
    assert state.projection_status == SyncStatus.CLEAN
    if change == "cancellation":
        assert plan.stripe_status == StripeStatus.CANCELED
    else:
        [payment] = await db_connection.exec(select(models.Payment))
        assert payment.paid_amount == 1999


async def test_interrupted_rebuild_is_discoverable(
    db_connection: DBConnection, config: models.AppConfig
) -> None:
    await save(db_connection, config, subscription(), EARLIER)
    await rebuild(db_connection, config)
    await save(db_connection, config, subscription("canceled"))
    [state] = await db_connection.exec(select(models.BillingProjectionState))
    assert state.projection_status == SyncStatus.PENDING and state.dirty_since
    await rebuild(db_connection, config)
    [state] = await db_connection.exec(select(models.BillingProjectionState))
    assert state.projection_status == SyncStatus.CLEAN and state.dirty_since is None


@pytest.mark.parametrize(
    "status,quantity,units",
    [
        ("active", None, 20),
        ("active", 0, 0),
        ("active", 1, 20),
        ("active", 2, 40),
        ("incomplete", 1, 0),
        ("unpaid", 1, 0),
        ("paused", 1, 0),
        ("trialing", 1, 20),
        ("past_due", 1, 0),
    ],
)
async def test_only_eligible_items_add_quota(
    db_connection: DBConnection,
    config: models.AppConfig,
    user: models.User,
    status: str,
    quantity: int | None,
    units: int,
) -> None:
    await save(db_connection, config, subscription(sub_id="sub_other"))
    await save(db_connection, config, subscription(status, quantity=quantity))
    await rebuild(db_connection, config)
    assert len(await db_connection.exec(select(models.Subscription))) == 2
    grants = await get_user_resources(config, db_connection, user)
    assert get_user_allocation_metered(config, grants)[METER].variable == 20 + units
    assert len(grants) == 1 + int(units > 0)


@pytest.mark.parametrize("version", ["2025-02-24.acacia", API_VERSION])
async def test_february_renewal_keeps_march_usage_until_the_actual_period_end(
    db_connection: DBConnection,
    config: models.AppConfig,
    user: models.User,
    version: str,
) -> None:
    meter = models.MeteredDefinition(usage_rollup=models.RollupType.CURRENT_CYCLE)
    config = config.model_copy(update={"BILLING_METERED": {METER: meter}})
    await save(db_connection, config, subscription(version=version))
    await save(db_connection, config, checkout())
    await rebuild(db_connection, config)
    await db_connection.insert(
        [
            models.MeteredUsage(
                user_id=user.id,
                metered_id=METER,
                metered_date=NOW.date().replace(day=1),
                metered_usage=20,
            )
        ]
    )
    # The single permanent debit on the 29th survives the renewal.
    for day, expected in [(29, 20), (31, 1)]:
        with freeze_time(NOW.replace(day=day), real_asyncio=True):
            grants = await get_user_resources(config, db_connection, user)
            assert len(grants) == 2
            totals = await get_user_metered_usage_cycle(
                config, grants, db_connection, user
            )
            assert totals.get(METER, 0) == expected
            allocation = get_user_allocation_metered(config, grants)
            async with asynccontextmanager(record_metered_usage(METER, 1))(
                user, allocation, config, config
            ):
                pass
            [debit] = await db_connection.exec(
                select(models.MeteredUsage).where(
                    models.MeteredUsage.metered_date == NOW.date().replace(day=day)
                )
            )
            assert debit.is_perpetual == (day == 29)


async def test_repricing_preserves_existing_subscription_and_one_time_grants(
    db_connection: DBConnection, config: models.AppConfig
) -> None:
    await save(db_connection, config, subscription())
    await save(db_connection, config, checkout())
    await rebuild(db_connection, config)
    for product in config.BILLING_PRODUCTS:
        price = product.prices[0]
        await upsert_price_mapping(
            config=config,
            db_connection=db_connection,
            product_id=product.id,
            price_id=price.id,
            frequency=price.frequency,
            stripe_price_id=f"new_{product.id}",
        )
    purchase = checkout().model_dump(mode="json")
    purchase.update(id="cs_new", payment_intent="pi_new")
    new_price = f"new_{models.ProductID.ONEOFF_50_ITEMS}"
    purchase["line_items"]["data"][0]["price"]["id"] = new_price
    await save(db_connection, config, Session.model_validate(purchase))
    await rebuild(db_connection, config)
    grants = await db_connection.exec(select(models.ResourceAccess))
    assert {g.stripe_price_id for g in grants} == {
        "price_pack",
        "price_plan",
        new_price,
    }
    assert len(await db_connection.exec(select(models.Payment))) == 2


async def test_checkout_discount_survives_replay(
    db_connection: DBConnection, config: models.AppConfig
) -> None:
    await save(db_connection, config, checkout(discount=500))
    for _ in range(2):
        await rebuild(db_connection, config)
        [payment] = await db_connection.exec(select(models.Payment))
        assert payment.paid_amount == 1499
        assert payment.total_price_amount == 1999
        assert payment.price_ratio == pytest.approx(1499 / 1999)
        assert len(await db_connection.exec(select(models.ResourceAccess))) == 1


@pytest.mark.parametrize("invoice_first", [True, False])
async def test_invoice_supplies_the_ledger_and_checkout_supplies_the_grant(
    db_connection: DBConnection,
    config: models.AppConfig,
    invoice_first: bool,
) -> None:
    bill, sale = invoice(999, 1000), checkout(invoice_id="in_test")
    first, second = (bill, sale) if invoice_first else (sale, bill)
    await save(db_connection, config, first)
    await rebuild(db_connection, config)
    early = await db_connection.exec(select(models.Payment))
    assert sorted(p.paid_amount for p in early) == (
        [999, 1000] if invoice_first else [1999]
    )
    await save(db_connection, config, second)
    for _ in range(2):
        await rebuild(db_connection, config)
        payments = await db_connection.exec(select(models.Payment))
        assert sorted(p.paid_amount for p in payments) == [999, 1000]
        assert all(p.stripe_invoice_id == "in_test" for p in payments)
        [grant] = await db_connection.exec(select(models.ResourceAccess))
        assert grant.stripe_price_id == "price_pack"


async def test_stale_worker_cannot_clear_first_failed_invoice(
    db_connection: DBConnection,
    config: models.AppConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await save(db_connection, config, subscription())
    stale = await build(db_connection, config)
    partial = invoice()
    partial.lines.has_more = True
    monkeypatch.setattr(
        stripe.Invoice,
        "list_lines_async",
        AsyncMock(side_effect=stripe.APIConnectionError("offline")),
    )
    with pytest.raises(stripe.APIConnectionError):
        await save(db_connection, config, partial)
    with pytest.raises(ValueError, match="dirty"):
        await persist_materialized_subscription_state(stale, config, db_connection)
    [state] = await db_connection.exec(select(models.BillingProjectionState))
    assert state.projection_status == SyncStatus.PENDING


@pytest.mark.parametrize("paid_first", [True, False])
async def test_conflicting_invoice_events_in_the_same_second_use_stripes_answer(
    paid_first: bool,
    db_connection: DBConnection,
    config: models.AppConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paid = invoice()
    lookup = AsyncMock(
        return_value=stripe.Invoice.construct_from(paid.model_dump(mode="json"), None)
    )
    monkeypatch.setattr(stripe.Invoice, "retrieve_async", lookup)
    unpaid = InvoiceModel.model_validate(
        {**paid.model_dump(mode="json"), "status": "open", "amount_paid": 0}
    )
    for event in (paid, unpaid) if paid_first else (unpaid, paid):
        await save(db_connection, config, event)
    await rebuild(db_connection, config)
    [payment] = await db_connection.exec(select(models.Payment))
    assert payment.paid_amount == 1999
    lookup.assert_awaited_once()


@pytest.mark.parametrize("family", ["subscription", "invoice", "checkout"])
async def test_page_failure_preserves_previous_snapshot_until_retry(
    db_connection: DBConnection,
    config: models.AppConfig,
    monkeypatch: pytest.MonkeyPatch,
    family: str,
) -> None:
    if family == "subscription":
        payload = subscription()
        field = "items"
        target = "stripe.SubscriptionItem.list_async"
    elif family == "checkout":
        payload = checkout()
        field = "line_items"
        target = "stripe.checkout.Session.list_line_items_async"
    else:
        payload = invoice()
        field = "lines"
        target = "stripe.Invoice.list_lines_async"
    await save(db_connection, config, payload, EARLIER)
    await rebuild(db_connection, config)
    [before] = await db_connection.exec(select(models.StripeObject))
    data = payload.model_dump(mode="json")
    first = data[field]
    first["has_more"] = True
    partial = type(payload).model_validate(data)
    [item] = first["data"]
    overlap = {**item, "id": item["id"] + "_2"}
    first["data"] = [item, overlap]
    last = {**item, "id": item["id"] + "_3"}
    second = {
        **first,
        "has_more": False,
        "data": [overlap, last],
    }
    fetch = AsyncMock()
    fetch.side_effect = [
        stripe.ListObject.construct_from(
            {**first, "data": [], "has_more": False}, None
        ),
        stripe.ListObject.construct_from(first, None),
        stripe.ListObject.construct_from(first, None),
    ]
    monkeypatch.setattr(target, fetch)
    next_page = AsyncMock(
        side_effect=[
            stripe.APIConnectionError("offline"),
            stripe.ListObject.construct_from(second, None),
        ]
    )
    monkeypatch.setattr(stripe.ListObject, "list_async", next_page)
    with pytest.raises(ValueError, match="no line items"):
        await save(db_connection, config, partial)
    with pytest.raises(stripe.APIConnectionError):
        await save(db_connection, config, partial)
    [after] = await db_connection.exec(select(models.StripeObject))
    assert after.subscription == before.subscription
    assert after.invoice == before.invoice
    assert after.checkout_session == before.checkout_session
    # An intervening replay of the previous event must not clear the retry marker.
    await save(db_connection, config, payload, EARLIER)
    [saved] = await db_connection.exec(select(models.StripeObject))
    assert saved.sync_status == SyncStatus.PENDING
    assert saved.latest_event_created_at == EARLIER
    [state] = await db_connection.exec(select(models.BillingProjectionState))
    assert state.projection_status == SyncStatus.PENDING
    rows = await db_connection.exec(
        select(models.ResourceAccess if family == "subscription" else models.Payment)
    )
    assert len(rows) == 1
    await save(db_connection, config, partial)
    await rebuild(db_connection, config)
    rows = await db_connection.exec(
        select(models.ResourceAccess if family == "subscription" else models.Payment)
    )
    assert len(rows) == 3
    [complete] = await db_connection.exec(select(models.StripeObject))
    payload_data = (
        complete.subscription or complete.invoice or complete.checkout_session
    )
    assert isinstance(payload_data, dict)
    assert {line["id"] for line in payload_data[field]["data"]} == {
        item["id"],
        overlap["id"],
        last["id"],
    }


@pytest.mark.parametrize("trial_units", [0, 3, 20])
async def test_trial_allowances_are_per_meter_and_end_on_activation(
    db_connection: DBConnection,
    config: models.AppConfig,
    user: models.User,
    trial_units: int,
) -> None:
    other = models.MeteredID.STORAGE
    gold, pack = models.BILLING_PRODUCTS
    plan = gold.model_copy(
        update={
            "entitlements": [
                models.CountDownMeteredAllocation(
                    asset=METER, quantity=20, trial_quantity=trial_units
                ),
                models.CountDownMeteredAllocation(
                    asset=other, quantity=10, trial_quantity=0
                ),
            ]
        }
    )
    config = config.model_copy(
        update={
            "BILLING_PRODUCTS": [plan, pack],
            "BILLING_METERED": {
                **config.BILLING_METERED,
                other: config.BILLING_METERED[METER],
            },
        }
    )
    await save(db_connection, config, subscription(sub_id="sub_other"))
    await save(db_connection, config, subscription("trialing"), EARLIER)
    await rebuild(db_connection, config)
    grants = await get_user_resources(config, db_connection, user)
    allocation = get_user_allocation_metered(config, grants)
    assert (allocation[METER].variable, allocation[other].variable) == (
        20 + trial_units,
        10,
    )
    assert len(grants) == 1 + int(trial_units > 0)
    await save(db_connection, config, subscription())
    await rebuild(db_connection, config)
    grants = await get_user_resources(config, db_connection, user)
    allocation = get_user_allocation_metered(config, grants)
    assert (allocation[METER].variable, allocation[other].variable) == (40, 20)


@pytest.mark.parametrize(
    "change, error",
    [
        ({"id": "sub_other"}, "different object"),
        ({"livemode": True}, "different object"),
        ({"customer": "cus_other"}, "customer changed"),
    ],
)
async def test_reconciliation_cannot_transfer_a_subscription(
    config: models.AppConfig,
    db_connection: DBConnection,
    monkeypatch: pytest.MonkeyPatch,
    change: dict,
    error: str,
) -> None:
    active = subscription()
    await save(db_connection, config, active)
    await rebuild(db_connection, config)
    remote = stripe.Subscription.construct_from(
        {**active.model_dump(mode="json"), **change}, None
    )
    monkeypatch.setattr(
        stripe.Subscription, "retrieve_async", AsyncMock(return_value=remote)
    )
    with pytest.raises(ValueError, match=error):
        await save(db_connection, config, subscription("canceled"))
    [snapshot] = await db_connection.exec(select(models.StripeObject))
    assert snapshot.stripe_customer_id == CUSTOMER
    assert snapshot.sync_status == SyncStatus.PENDING
    [plan] = await db_connection.exec(select(models.Subscription))
    assert plan.stripe_status == StripeStatus.ACTIVE


async def test_missing_or_reassigned_user_cannot_receive_a_projection(
    config: models.AppConfig,
    db_connection: DBConnection,
    user: models.User,
) -> None:
    from uuid import uuid4

    await save(db_connection, config, checkout())
    await rebuild(db_connection, config)
    unknown = MaterializeSubscriptionsRequest(stripe_customer_id="cus_unknown")
    with pytest.raises(ValueError, match="Could not find local user"):
        await load_materialization_context(unknown, config, db_connection)
    for user_id, error in [(uuid4(), "was not found"), (user.id, "does not match")]:
        state = MaterializedSubscriptionState(
            stripe_customer_id="cus_unknown", user_id=user_id
        )
        with pytest.raises(ValueError, match=error):
            await persist_materialized_subscription_state(state, config, db_connection)
    [grant] = await db_connection.exec(select(models.ResourceAccess))
    assert grant.user_id == user.id and grant.stripe_price_id == "price_pack"


@pytest.mark.parametrize(
    "family, field",
    [
        ("invoice", "lines"),
        ("checkout_session", "line_items"),
        ("subscription", "items"),
    ],
)
async def test_incomplete_pages_cannot_produce_a_partial_projection(
    db_connection: DBConnection,
    config: models.AppConfig,
    family: str,
    field: str,
) -> None:
    payload = {
        "invoice": invoice,
        "checkout_session": checkout,
        "subscription": subscription,
    }[family]()
    raw = payload.model_dump(mode="json")
    raw[field]["has_more"] = True
    await db_connection.insert(
        [
            models.StripeObject(
                stripe_id=raw["id"],
                stripe_customer_id=CUSTOMER,
                object_type=raw["object"],
                sync_status=SyncStatus.CLEAN,
                livemode=False,
                **{family: raw},
            )
        ]
    )
    with pytest.raises(ValueError, match="Incomplete"):
        await rebuild(db_connection, config)
    assert await db_connection.exec(select(models.Payment)) == []
    assert await db_connection.exec(select(models.ResourceAccess)) == []


async def test_subscription_checkout_links_plan_without_double_fulfillment(
    db_connection: DBConnection,
    config: models.AppConfig,
) -> None:
    session = Session.model_validate(
        {
            **checkout().model_dump(mode="json"),
            "mode": "subscription",
            "subscription": "sub_test",
        }
    )
    await save(db_connection, config, session)
    await save(db_connection, config, subscription())
    await rebuild(db_connection, config)
    [plan] = await db_connection.exec(select(models.Subscription))
    assert plan.stripe_checkout_session_id == session.id
    [grant] = await db_connection.exec(select(models.ResourceAccess))
    assert not grant.is_perpetual and grant.stripe_price_id == "price_plan"
    assert await db_connection.exec(select(models.Payment)) == []


@pytest.mark.parametrize("missing_price", [True, False])
async def test_unmapped_checkout_cannot_replace_previous_grants(
    db_connection: DBConnection, config: models.AppConfig, missing_price: bool
) -> None:
    await save(db_connection, config, subscription())
    await rebuild(db_connection, config)
    raw = checkout().model_dump(mode="json")
    item = raw["line_items"]["data"][0]
    if missing_price:
        item["price"] = None
    else:
        item["price"]["id"] = "price_unknown"
    await save(db_connection, config, Session.model_validate(raw))
    with pytest.raises(
        ValueError, match="has no price" if missing_price else "Local plan not found"
    ):
        await rebuild(db_connection, config)
    [grant] = await db_connection.exec(select(models.ResourceAccess))
    assert grant.stripe_price_id == "price_plan"
    assert await db_connection.exec(select(models.Payment)) == []


async def test_zero_quantity_and_unpriced_invoice_line_grant_no_units(
    db_connection: DBConnection, config: models.AppConfig
) -> None:
    raw = checkout(discount=1999).model_dump(mode="json")
    raw["line_items"]["data"][0]["quantity"] = 0
    await save(db_connection, config, Session.model_validate(raw))
    raw = invoice().model_dump(mode="json")
    raw["lines"]["data"][0]["pricing"] = None
    await save(db_connection, config, InvoiceModel.model_validate(raw))
    await rebuild(db_connection, config)
    assert await db_connection.exec(select(models.ResourceAccess)) == []
    [payment] = await db_connection.exec(select(models.Payment))
    assert payment.paid_amount == 0


async def test_empty_checkout_does_not_replace_a_paid_snapshot(
    db_connection: DBConnection,
    config: models.AppConfig,
) -> None:
    from unittest.mock import patch

    from mountaineer_billing.stripe.types import StripeCheckoutSessionAdapter

    session = checkout()
    await save(db_connection, config, session, EARLIER)
    with (
        patch.object(
            StripeCheckoutSessionAdapter, "validate_python", return_value=None
        ),
        pytest.raises(ValueError, match="Missing checkout session"),
    ):
        await save(db_connection, config, session)
    [saved] = await db_connection.exec(select(models.StripeObject))
    assert saved.latest_event_created_at == EARLIER
    await rebuild(db_connection, config)
    [payment] = await db_connection.exec(select(models.Payment))
    assert payment.paid_amount == session.amount_total
