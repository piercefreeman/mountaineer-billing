from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from inspect import unwrap
from uuid import UUID, uuid4

import pytest
from iceaxe import DBConnection, select
from pydantic import BaseModel

from mountaineer_billing.__tests__ import conf_models as models
from mountaineer_billing.__tests__.daemons.payloads import (
    API_VERSION,
    build_active_subscription,
    build_invoice_payload,
    build_one_time_price,
    build_paid_session,
    build_unpaid_session,
)
from mountaineer_billing.daemons import reload_stripe_object as reload
from mountaineer_billing.daemons.reload_stripe_object import (
    ReloadStripeObject,
    ReloadStripeObjectResponse,
)
from mountaineer_billing.enums import SyncStatus
from mountaineer_billing.models import PrepaidTerms
from mountaineer_billing.stripe.v2026_03_25_dahlia.models import (
    ChargeModel,
    CustomerModel,
    Event,
    PaymentIntent,
    PriceModel,
    ProductModel,
    SubscriptionModel,
)
from mountaineer_billing.stripe.v2026_03_25_dahlia.models.checkout import (
    Session,
)


def build_charge_payload() -> tuple[ChargeModel, str | None]:
    customer_id = "cus_charge"
    return (
        ChargeModel.model_validate(
            {
                "object": "charge",
                "id": "ch_test",
                "created": 1,
                "livemode": False,
                "amount": 100,
                "amount_captured": 100,
                "amount_refunded": 0,
                "billing_details": {},
                "captured": True,
                "currency": "usd",
                "customer": customer_id,
                "disputed": False,
                "metadata": {},
                "paid": True,
                "refunded": False,
                "status": "succeeded",
            }
        ),
        customer_id,
    )


def build_customer_payload() -> tuple[CustomerModel, str | None]:
    customer_id = "cus_test"
    return (
        CustomerModel.model_validate(
            {
                "object": "customer",
                "id": customer_id,
                "created": 1,
                "livemode": False,
            }
        ),
        customer_id,
    )


def build_upcoming_invoice_payload(
    *,
    invoice_id: str | None,
) -> tuple[dict[str, object], str | None]:
    customer_id = "cus_upcoming_invoice"
    payload: dict[str, object] = {
        "object": "invoice",
        "amount_due": 100,
        "amount_overpaid": 0,
        "amount_paid": 0,
        "amount_remaining": 100,
        "amount_shipping": 0,
        "attempt_count": 0,
        "attempted": False,
        "auto_advance": False,
        "automatic_tax": {"enabled": False},
        "billing_reason": "upcoming",
        "collection_method": "charge_automatically",
        "created": 1,
        "currency": "usd",
        "customer": customer_id,
        "default_tax_rates": [],
        "discounts": [],
        "issuer": {"type": "self"},
        "lines": {
            "object": "list",
            "data": [],
            "has_more": False,
            "url": "/v1/invoices/upcoming_in_test/lines",
        },
        "livemode": False,
        "payment_settings": {"payment_method_options": {}},
        "period_end": 2,
        "period_start": 1,
        "post_payment_credit_notes_amount": 0,
        "pre_payment_credit_notes_amount": 0,
        "starting_balance": 0,
        "status": "draft",
        "status_transitions": {},
        "subtotal": 100,
        "total": 100,
    }
    if invoice_id is not None:
        payload["id"] = invoice_id
    return payload, customer_id


def build_payment_intent_payload() -> tuple[PaymentIntent, str | None]:
    customer_id = "cus_payment_intent"
    return (
        PaymentIntent.model_validate(
            {
                "object": "payment_intent",
                "id": "pi_test",
                "created": 1,
                "customer": customer_id,
                "livemode": False,
                "status": "succeeded",
            }
        ),
        customer_id,
    )


def build_price_payload() -> tuple[PriceModel, str | None]:
    return build_one_time_price(price_id="price_test", product_id="prod_test"), None


def build_product_payload() -> tuple[ProductModel, str | None]:
    return (
        ProductModel.model_validate(
            {
                "object": "product",
                "id": "prod_test",
                "active": True,
                "created": 1,
                "images": [],
                "livemode": False,
                "marketing_features": [],
                "metadata": {},
                "name": "Test Product",
                "updated": 2,
            }
        ),
        None,
    )


def build_subscription_payload() -> tuple[SubscriptionModel, str | None]:
    customer_id = "cus_subscription"
    return build_active_subscription(customer_id=customer_id), customer_id


def build_event_model(
    *,
    event_id: str,
    event_type: str,
    object_model: BaseModel | dict[str, object],
) -> Event:
    object_payload = (
        object_model.model_dump(mode="json")
        if isinstance(object_model, BaseModel)
        else object_model
    )
    return Event.model_validate(
        {
            "id": event_id,
            "object": "event",
            "api_version": API_VERSION,
            "created": 1,
            "data": {
                "object": object_payload,
            },
            "livemode": False,
            "pending_webhooks": 0,
            "type": event_type,
        }
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("event_type", "object_type", "typed_field", "payload_builder"),
    [
        ("charge.succeeded", "charge", "charge", build_charge_payload),
        (
            "checkout.session.completed",
            "checkout.session",
            "checkout_session",
            build_unpaid_session,
        ),
        ("customer.updated", "customer", "customer", build_customer_payload),
        ("invoice.paid", "invoice", "invoice", build_invoice_payload),
        (
            "payment_intent.succeeded",
            "payment_intent",
            "payment_intent",
            build_payment_intent_payload,
        ),
        ("price.updated", "price", "price", build_price_payload),
        ("product.updated", "product", "product", build_product_payload),
        (
            "customer.subscription.updated",
            "subscription",
            "subscription",
            build_subscription_payload,
        ),
    ],
)
async def test_reload_stripe_object_workflow_happy_path(
    db_connection: DBConnection,
    user: models.User,
    event_type: str,
    object_type: str,
    typed_field: str,
    payload_builder: Callable[[], tuple[BaseModel, str | None]],
) -> None:
    object_model, expected_customer_id = payload_builder()
    event_id = uuid4()
    event_model = build_event_model(
        event_id=f"evt_{object_type.replace('.', '_')}",
        event_type=event_type,
        object_model=object_model,
    )
    expected_response = ReloadStripeObjectResponse(
        event_id=event_id,
        stripe_event_id=event_model.id,
        stripe_object_id=object_model.model_dump(mode="json")["id"],
        object_type=object_type,
        stripe_customer_id=expected_customer_id,
    )
    if expected_customer_id is not None:
        user.stripe_customer_id = expected_customer_id
        await db_connection.update([user])

    await db_connection.insert(
        [
            models.StripeEvent(
                id=event_id,
                stripe_event_id=event_model.id,
                stripe_event_type=event_type,
                stripe_object_id=expected_response.stripe_object_id,
                stripe_object_type=object_type,
                stripe_customer_id=expected_customer_id,
                livemode=False,
                stripe_created_at=datetime.now(UTC),
                payload=event_model.model_dump(mode="json"),
            )
        ]
    )

    workflow = ReloadStripeObject()
    # Check each write before replay can repair it.
    for run in (ReloadStripeObject.run, unwrap(ReloadStripeObject.run)):
        assert await run(workflow, event_id=event_id) == expected_response
        saved_objects = await db_connection.exec(
            select(models.StripeObject).where(
                models.StripeObject.stripe_id == expected_response.stripe_object_id
            )
        )

        assert len(saved_objects) == 1
        saved_object = saved_objects[0]
        assert saved_object.object_type == object_type
        assert saved_object.sync_status == SyncStatus.CLEAN
        assert saved_object.stripe_customer_id == expected_customer_id
        typed_payload = getattr(saved_object, typed_field)
        assert isinstance(typed_payload, dict)
        assert typed_payload["id"] == expected_response.stripe_object_id

        projection_states = await db_connection.exec(
            select(models.BillingProjectionState).where(
                models.BillingProjectionState.stripe_customer_id == expected_customer_id
            )
        )
        if expected_customer_id is None:
            assert projection_states == []
        else:
            assert len(projection_states) == 1
            assert projection_states[0].projection_status == SyncStatus.CLEAN


@pytest.mark.asyncio
async def test_reload_stripe_object_workflow_ignores_unsupported_payload(
    db_connection: DBConnection,
) -> None:
    class PaymentMethodPayload(BaseModel):
        object: str = "payment_method"
        id: str = "pm_test"
        customer: str = "cus_payment_method"

    event_id = uuid4()
    event_model = build_event_model(
        event_id="evt_payment_method",
        event_type="payment_method.attached",
        object_model=PaymentMethodPayload(),
    )

    await db_connection.insert(
        [
            models.StripeEvent(
                id=event_id,
                stripe_event_id=event_model.id,
                stripe_event_type=event_model.type,
                stripe_object_id="pm_test",
                stripe_object_type="payment_method",
                stripe_customer_id="cus_payment_method",
                livemode=False,
                stripe_created_at=datetime.now(UTC),
                payload=event_model.model_dump(mode="json"),
            )
        ]
    )

    workflow = ReloadStripeObject()
    response = await workflow.run(event_id=event_id)
    assert await unwrap(ReloadStripeObject.run)(workflow, event_id=event_id) == response

    assert response == ReloadStripeObjectResponse(
        event_id=event_id,
        stripe_event_id="evt_payment_method",
        stripe_object_id="evt_payment_method",
        object_type="unsupported",
        stripe_customer_id=None,
    )
    assert await db_connection.exec(select(models.StripeObject)) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("invoice_id",),
    [
        (None,),
        ("upcoming_in_test",),
    ],
    ids=["missing_id", "with_id"],
)
async def test_reload_stripe_object_workflow_ignores_upcoming_invoice_preview(
    db_connection: DBConnection,
    invoice_id: str | None,
) -> None:
    invoice_payload, customer_id = build_upcoming_invoice_payload(invoice_id=invoice_id)
    event_id = uuid4()
    event_model = build_event_model(
        event_id="evt_invoice_upcoming",
        event_type="invoice.upcoming",
        object_model=invoice_payload,
    )

    await db_connection.insert(
        [
            models.StripeEvent(
                id=event_id,
                stripe_event_id=event_model.id,
                stripe_event_type=event_model.type,
                stripe_object_id=None,
                stripe_object_type="invoice",
                stripe_customer_id=customer_id,
                livemode=False,
                stripe_created_at=datetime.now(UTC),
                payload=event_model.model_dump(mode="json"),
            )
        ]
    )

    workflow = ReloadStripeObject()
    response = await workflow.run(event_id=event_id)
    assert await unwrap(ReloadStripeObject.run)(workflow, event_id=event_id) == response

    assert response == ReloadStripeObjectResponse(
        event_id=event_id,
        stripe_event_id="evt_invoice_upcoming",
        stripe_object_id="evt_invoice_upcoming",
        object_type="unsupported",
        stripe_customer_id=None,
    )
    assert await db_connection.exec(select(models.StripeObject)) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("included", ["missing", "partial", "empty"])
async def test_paid_checkout_fetches_missing_or_partial_items(
    config: models.AppConfig,
    db_connection: DBConnection,
    user: models.User,
    monkeypatch: pytest.MonkeyPatch,
    included: str,
) -> None:
    from unittest.mock import AsyncMock

    import stripe

    from mountaineer_billing import Prepaid
    from mountaineer_billing.daemons.materialize_subscriptions import (
        MaterializeSubscriptions,
    )
    from mountaineer_billing.daemons.reload_stripe_object import (
        upsert_stripe_object_snapshot,
    )

    customer = "cus_checkout"
    raw = build_paid_session(customer_id=customer)
    raw["client_reference_id"] = str(user.id)
    items = raw.pop("line_items")
    items["has_more"] = True
    [item] = items["data"]
    if included == "partial":
        raw["line_items"] = items
    elif included != "missing":
        raw["line_items"] = {**items, "data": [], "has_more": False}
    session = Session.model_validate(raw)
    page = stripe.ListObject.construct_from(items, None)
    next_page = AsyncMock(
        return_value=stripe.ListObject.construct_from(
            {**items, "data": [{**item, "id": "li_2"}], "has_more": False}, None
        )
    )
    monkeypatch.setattr(stripe.ListObject, "list_async", next_page)
    fetch = AsyncMock(return_value=page)
    monkeypatch.setattr(stripe.checkout.Session, "list_line_items_async", fetch)
    await db_connection.insert(
        [
            models.ProductPrice(
                product_id=models.ProductID.ONEOFF_50_ITEMS,
                price_id=models.PriceID.DEFAULT,
                frequency=models.PriceBillingInterval.ONETIME,
                stripe_price_id=item["price"]["id"],
            )
        ]
    )
    await upsert_stripe_object_snapshot(
        object_type="checkout.session",
        object_payload=session,
        livemode=False,
        latest_event_created_at=None,
        config=config,
        db_connection=db_connection,
    )
    fetch.assert_awaited_once()
    next_page.assert_awaited_once()
    for _ in range(2):
        await MaterializeSubscriptions().run(
            stripe_customer_id=customer, internal_user_id=user.id
        )
        assert (
            await Prepaid(
                config, db_connection, user, models.MeteredID.ITEM_GENERATION
            ).balance()
            == 100
        )
        payments = await db_connection.exec(select(models.Payment))
        assert sum(payment.paid_amount for payment in payments) == 3998


@pytest.mark.parametrize(
    "value, expected",
    [
        (None, None),
        (0.5, datetime(1970, 1, 1, microsecond=500000, tzinfo=UTC)),
        (datetime(2026, 1, 1), datetime(2026, 1, 1, tzinfo=UTC)),
        (
            datetime.fromisoformat("2025-12-31T23:00-01:00"),
            datetime(2026, 1, 1, tzinfo=UTC),
        ),
        ("2026-01-01", datetime(2026, 1, 1, tzinfo=UTC)),
        ("2026-01-01T02:00+02:00", datetime(2026, 1, 1, tzinfo=UTC)),
        ("invalid", None),
        ({}, None),
    ],
)
def test_stripe_timestamps_are_utc(value: object, expected: datetime | None) -> None:
    result = reload.to_datetime(value)
    assert result == expected
    assert result is None or result.tzinfo is UTC


USER_ID = uuid4()


@pytest.mark.parametrize(
    "payload, expected",
    [
        ({"metadata": {"internal_user_id": "invalid"}}, None),
        ({"object": "checkout.session", "client_reference_id": "invalid"}, None),
        ({"object": "checkout.session", "client_reference_id": str(USER_ID)}, USER_ID),
        ({"customer": {"metadata": {"internal_user_id": str(USER_ID)}}}, USER_ID),
        ({"customer": "cus_1"}, None),
    ],
)
def test_extract_internal_user_id(payload: dict, expected: UUID | None) -> None:
    assert reload.extract_internal_user_id(payload) == expected


@pytest.mark.asyncio
async def test_missing_event_cannot_be_replayed(db_connection: DBConnection) -> None:
    request = reload.ReloadStripeObjectRequest(event_id=uuid4())
    with pytest.raises(ValueError, match=f"{request.event_id} was not found"):
        await reload.load_saved_stripe_event(request)
    assert await db_connection.exec(select(models.StripeObject)) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "action",
    [
        reload.reload_charge,
        reload.reload_checkout_session,
        reload.reload_customer,
        reload.reload_invoice,
        reload.reload_payment_intent,
        reload.reload_price,
        reload.reload_product,
        reload.reload_subscription,
    ],
)
async def test_reload_requires_its_own_payload(
    action: Callable[..., Awaitable[ReloadStripeObjectResponse]],
) -> None:
    event = build_event_model(
        event_id="evt_1",
        event_type="payment_method.attached",
        object_model={"object": "payment_method", "id": "pm_test"},
    )
    request = reload.LoadSavedStripeEventResponse(
        event_id=uuid4(),
        stripe_event_id=event.id,
        livemode=False,
        payload=reload.ReloadStripeObjectPayload(event=event),
    )
    with pytest.raises(ValueError, match="payload is required"):
        await unwrap(action)(request)


@pytest.mark.parametrize(
    "raw, error",
    [
        ({"object": "customer"}, "missing an id"),
        (
            {"object": "customer", "id": "cus_1", "mountaineer_billing_api_version": 1},
            "invalid api version",
        ),
    ],
)
@pytest.mark.asyncio
async def test_invalid_snapshot_identity_never_claims_a_row(
    config: models.AppConfig,
    db_connection: DBConnection,
    raw: dict,
    error: str,
) -> None:
    from pydantic import RootModel

    with pytest.raises(ValueError, match=error):
        await reload.upsert_stripe_object_snapshot(
            object_type="customer",
            object_payload=RootModel(raw),
            livemode=False,
            latest_event_created_at=None,
            config=config,
            db_connection=db_connection,
        )
    assert await db_connection.exec(select(models.StripeObject)) == []


def test_legacy_stripe_serialization_and_unsupported_objects() -> None:
    from mountaineer_billing.cli.sync_up import RemoteProduct

    class LegacyProduct:
        def to_dict_recursive(self) -> dict[str, str]:
            return {"id": "prod_1", "name": "Gold"}

    product = LegacyProduct()
    assert reload.stripe_object_to_dict(product) == {"id": "prod_1", "name": "Gold"}
    assert RemoteProduct.model_validate(product).id == "prod_1"
    with pytest.raises(ValueError, match="Cannot serialize stripe object"):
        reload.stripe_object_to_dict("prod_1")
    with pytest.raises(ValueError, match="valid dictionary"):
        RemoteProduct.model_validate("prod_1")


@pytest.mark.parametrize(
    "target, field, value, error",
    [
        ("session", "customer", "cus_other", "customer mismatch"),
        ("session", "client_reference_id", "someone_else", "customer mismatch"),
        ("session", "currency", "eur", "payment mismatch"),
        ("session", "amount_total", 1, "payment mismatch"),
        ("session", "payment_intent", None, "completed one-time"),
        ("session", "payment_intent", "", "completed one-time"),
        ("session", "subscription", "sub_other", "completed one-time"),
        ("session", "mode", "setup", "payment session"),
        ("session", "status", "open", "completed one-time"),
        ("items", "data", [], "one prepaid pack"),
        ("items", "has_more", True, "one prepaid pack"),
        ("price", "id", "price_other", "pack mismatch"),
        ("price", "unit_amount", 1, "pack price mismatch"),
        ("price", "currency", "eur", "pack price mismatch"),
        ("item", "quantity", 2, "pack mismatch"),
        ("item", "quantity", 0, "pack mismatch"),
        ("item", "quantity", None, "pack mismatch"),
        ("item", "amount_total", 1, "pack total mismatch"),
        ("item", "amount_subtotal", 1, "pack total mismatch"),
        ("item", "currency", "eur", "pack total mismatch"),
    ],
)
def test_prepaid_checkout_requires_exact_payment(
    target: str, field: str, value: object, error: str
) -> None:
    user_id = uuid4()
    terms = PrepaidTerms(
        user_id=str(user_id),
        stripe_customer_id="cus_pack",
        stripe_price_id="price_pack",
        product_id=models.ProductID.ONEOFF_50_ITEMS,
        price_id=models.PriceID.DEFAULT,
        metered_id=models.MeteredID.ITEM_GENERATION,
        units=50,
        amount=1999,
        currency="usd",
    )
    raw = build_paid_session(customer_id="cus_pack")
    raw["client_reference_id"] = str(user_id)
    items = raw["line_items"]
    [item] = items["data"]
    parts = {"session": raw, "items": items, "item": item, "price": item["price"]}
    parts[target][field] = value
    session = Session.model_validate(raw)
    with pytest.raises(ValueError, match=error):
        reload.validate_prepaid_checkout(
            session, terms, user_id=user_id, stripe_customer_id="cus_pack"
        )
