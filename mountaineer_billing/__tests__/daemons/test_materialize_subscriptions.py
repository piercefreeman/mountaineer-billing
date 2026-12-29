from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from inspect import unwrap
from uuid import uuid4

import pytest
from iceaxe import DBConnection, select

from mountaineer_billing.__tests__ import conf_models as models
from mountaineer_billing.__tests__.daemons.payloads import (
    API_VERSION,
    build_active_subscription,
    build_one_time_price,
)
from mountaineer_billing.daemons.materialize_subscriptions import (
    LoadMaterializationContextResponse,
    MaterializeSubscriptions,
    MaterializeSubscriptionsResponse,
    build_materialized_subscription_state,
    invoice_line_price,
)
from mountaineer_billing.enums import StripeStatus, SyncStatus
from mountaineer_billing.stripe.v2025_02_24_acacia.models import LineItem as AcaciaLine
from mountaineer_billing.stripe.v2025_03_31_basil.models import LineItem as BasilLine
from mountaineer_billing.stripe.v2026_03_25_dahlia.models import (
    InvoiceModel,
    PriceModel,
)
from mountaineer_billing.stripe.v2026_03_25_dahlia.models._internal import (
    BillingBillResourceInvoicingLinesParentsInvoiceLineItemParent,
    BillingBillResourceInvoicingLinesParentsInvoiceLineItemSubscriptionItemParent,
    BillingBillResourceInvoicingPricingPricing,
    BillingBillResourceInvoicingPricingPricingPriceDetails,
    InvoiceLineItemPeriod,
    LineItem,
    Lines,
)
from mountaineer_billing.stripe.v2026_03_25_dahlia.models.checkout import Session


def test_invoice_line_price_across_basil_transition() -> None:
    line = dict(
        id="il_1",
        object="line_item",
        amount=200,
        currency="usd",
        discountable=False,
        discounts=[],
        livemode=False,
        metadata={},
        period=dict(start=1, end=2),
    )
    legacy = dict(
        line, proration=False, tax_amounts=[], tax_rates=[], type="invoiceitem"
    )
    price = build_one_time_price(
        price_id="price_1", product_id="prod_1", unit_amount=200
    )
    acacia = AcaciaLine.model_validate(
        dict(legacy, price=price.model_dump(mode="json"))
    )
    pricing = dict(
        type="price_details", price_details=dict(price="price_1", product="prod_1")
    )
    basil = BasilLine.model_validate(
        dict(line, pricing=dict(pricing, unit_amount_decimal="200.00"))
    )
    fractional = BasilLine.model_validate(
        dict(line, pricing=dict(pricing, unit_amount_decimal="200.25"))
    )

    assert invoice_line_price(acacia) == invoice_line_price(basil) == ("price_1", 200)
    assert invoice_line_price(fractional) == ("price_1", None)
    assert invoice_line_price(AcaciaLine.model_validate(legacy)) == (None, None)
    assert invoice_line_price(BasilLine.model_validate(line)) == (None, None)


@pytest.mark.asyncio
async def test_build_materialized_subscription_state_supports_modern_invoice_shapes() -> (
    None
):
    user_id = uuid4()
    price = PriceModel.model_construct(
        id="price_test",
        product="prod_test",
        unit_amount=2999,
    )
    line_item = LineItem.model_construct(
        amount=2999,
        currency="usd",
        discountable=False,
        discounts=[],
        id="il_test",
        livemode=False,
        metadata={},
        object="line_item",
        parent=BillingBillResourceInvoicingLinesParentsInvoiceLineItemParent.model_construct(
            type="subscription_item_details",
            subscription_item_details=BillingBillResourceInvoicingLinesParentsInvoiceLineItemSubscriptionItemParent.model_construct(
                proration=False,
                subscription="sub_test",
                subscription_item="si_test",
            ),
        ),
        period=InvoiceLineItemPeriod.model_construct(start=1, end=2),
        pricing=BillingBillResourceInvoicingPricingPricing.model_construct(
            type="price_details",
            unit_amount_decimal=Decimal("2999"),
            price_details=BillingBillResourceInvoicingPricingPricingPriceDetails.model_construct(
                price=price,
                product="prod_test",
            ),
        ),
        quantity=1,
        subtotal=2999,
    )
    invoice = InvoiceModel.model_construct(
        id="in_test",
        amount_paid=2999,
        lines=Lines.model_construct(
            data=[line_item],
            has_more=False,
            object="list",
            url="/v1/invoices/in_test/lines",
        ),
        status="paid",
    )
    context = LoadMaterializationContextResponse.model_construct(
        stripe_customer_id="cus_test",
        user_id=user_id,
        checkout_sessions=[],
        invoices=[invoice],
        subscriptions=[],
    )

    state = await build_materialized_subscription_state(context)

    assert len(state.payments) == 1
    assert state.payments[0].paid_amount == 2999
    assert state.payments[0].total_price_amount == 2999
    assert state.payments[0].stripe_customer_id == "cus_test"
    assert state.payments[0].stripe_invoice_id == "in_test"
    assert state.payments[0].stripe_price_id == "price_test"
    assert state.payments[0].stripe_subscription_id == "sub_test"


@pytest.mark.asyncio
async def test_build_materialized_subscription_state_uses_modern_unit_amount_for_price_ratio() -> (
    None
):
    user_id = uuid4()
    price = PriceModel.model_construct(
        id="price_test",
        product="prod_test",
        unit_amount=2000,
    )
    line_item = LineItem.model_construct(
        amount=3000,
        currency="usd",
        discountable=True,
        discounts=[],
        id="il_discounted",
        livemode=False,
        metadata={},
        object="line_item",
        parent=BillingBillResourceInvoicingLinesParentsInvoiceLineItemParent.model_construct(
            type="subscription_item_details",
            subscription_item_details=BillingBillResourceInvoicingLinesParentsInvoiceLineItemSubscriptionItemParent.model_construct(
                proration=False,
                subscription="sub_test",
                subscription_item="si_test",
            ),
        ),
        period=InvoiceLineItemPeriod.model_construct(start=1, end=2),
        pricing=BillingBillResourceInvoicingPricingPricing.model_construct(
            type="price_details",
            unit_amount_decimal=Decimal("2000"),
            price_details=BillingBillResourceInvoicingPricingPricingPriceDetails.model_construct(
                price=price,
                product="prod_test",
            ),
        ),
        quantity=2,
        subtotal=4000,
    )
    invoice = InvoiceModel.model_construct(
        id="in_discounted",
        amount_paid=3000,
        lines=Lines.model_construct(
            data=[line_item],
            has_more=False,
            object="list",
            url="/v1/invoices/in_discounted/lines",
        ),
        status="paid",
    )
    context = LoadMaterializationContextResponse.model_construct(
        stripe_customer_id="cus_test",
        user_id=user_id,
        checkout_sessions=[],
        invoices=[invoice],
        subscriptions=[],
    )

    state = await build_materialized_subscription_state(context)

    assert len(state.payments) == 1
    assert state.payments[0].paid_amount == 3000
    assert state.payments[0].total_price_amount == 4000
    assert state.payments[0].price_ratio == pytest.approx(0.75)


@pytest.mark.asyncio
async def test_materialize_subscriptions_workflow_happy_path(
    db_connection: DBConnection,
    user: models.User,
) -> None:
    stripe_customer_id = "cus_materialize"
    price = build_one_time_price(
        price_id="price_test", product_id="prod_test", unit_amount=2999
    )
    checkout_session = Session.model_validate(
        {
            "object": "checkout.session",
            "id": "cs_test",
            "amount_subtotal": 2999,
            "amount_total": 2999,
            "automatic_tax": {"enabled": False},
            "created": 1,
            "currency": "usd",
            "custom_fields": [],
            "custom_text": {},
            "customer": stripe_customer_id,
            "expires_at": 2,
            "line_items": {
                "object": "list",
                "data": [
                    {
                        "id": "li_checkout_1",
                        "object": "item",
                        "amount_discount": 0,
                        "amount_subtotal": 2999,
                        "amount_tax": 0,
                        "amount_total": 2999,
                        "currency": "usd",
                        "price": price.model_dump(mode="json"),
                        "quantity": 1,
                    }
                ],
                "has_more": False,
                "url": "/v1/checkout/sessions/cs_test/line_items",
            },
            "livemode": False,
            "mode": "payment",
            "payment_intent": "pi_test",
            "payment_method_types": ["card"],
            "payment_status": "paid",
            "shipping_options": [],
        }
    )
    subscription = build_active_subscription(customer_id=stripe_customer_id)
    now = datetime.now(UTC)

    await db_connection.insert(
        [
            models.ProductPrice(
                product_id=models.ProductID.SUBSCRIPTION_GOLD,
                price_id=models.PriceID.DEFAULT,
                frequency=models.PriceBillingInterval.MONTH,
                stripe_price_id="price_test",
            ),
            models.StripeObject(
                stripe_id="cs_test",
                object_type="checkout.session",
                livemode=False,
                api_version=API_VERSION,
                checkout_session=checkout_session.model_dump(mode="json"),
                stripe_customer_id=stripe_customer_id,
                internal_user_id=user.id,
                sync_status=SyncStatus.CLEAN,
                last_reconciled_at=now,
                latest_event_created_at=now,
            ),
            models.StripeObject(
                stripe_id="sub_test",
                object_type="subscription",
                livemode=False,
                api_version=API_VERSION,
                subscription=subscription.model_dump(mode="json"),
                stripe_customer_id=stripe_customer_id,
                internal_user_id=user.id,
                sync_status=SyncStatus.CLEAN,
                last_reconciled_at=now,
                latest_event_created_at=now,
            ),
        ]
    )

    expected_response = MaterializeSubscriptionsResponse(
        stripe_customer_id=stripe_customer_id,
        user_id=user.id,
        checkout_session_count=1,
        subscription_count=1,
        resource_access_count=1,
        payment_count=1,
    )

    workflow = MaterializeSubscriptions()
    # A redelivered event must replace the projection without duplicating grants.
    for run in (MaterializeSubscriptions.run, unwrap(MaterializeSubscriptions.run)):
        response = await run(
            workflow,
            stripe_customer_id=stripe_customer_id,
            internal_user_id=user.id,
        )
        assert response == expected_response
    checkout_sessions = await db_connection.exec(select(models.CheckoutSession))
    subscriptions = await db_connection.exec(select(models.Subscription))
    resource_access = await db_connection.exec(select(models.ResourceAccess))
    payments = await db_connection.exec(select(models.Payment))
    projection_states = await db_connection.exec(select(models.BillingProjectionState))
    refreshed_users = await db_connection.exec(
        select(models.User).where(models.User.id == user.id)
    )

    assert len(checkout_sessions) == 1
    assert checkout_sessions[0].stripe_checkout_session_id == "cs_test"
    assert checkout_sessions[0].stripe_payment_intent_id == "pi_test"
    assert checkout_sessions[0].stripe_customer_id == stripe_customer_id

    assert len(subscriptions) == 1
    assert subscriptions[0].stripe_subscription_id == "sub_test"
    assert subscriptions[0].stripe_status == StripeStatus.ACTIVE

    assert len(resource_access) == 1
    assert resource_access[0].is_perpetual is True
    assert resource_access[0].stripe_price_id == "price_test"
    assert resource_access[0].product_id == models.ProductID.SUBSCRIPTION_GOLD

    assert len(payments) == 1
    assert payments[0].paid_amount == 2999
    assert payments[0].stripe_customer_id == stripe_customer_id
    assert payments[0].stripe_price_id == "price_test"

    assert len(projection_states) == 1
    assert projection_states[0].projection_status == SyncStatus.CLEAN
    assert projection_states[0].stripe_customer_id == stripe_customer_id

    assert len(refreshed_users) == 1
    assert refreshed_users[0].stripe_customer_id == stripe_customer_id


@pytest.mark.parametrize(
    "status, expected",
    [(None, None), ("future_status", None), ("trialing", StripeStatus.TRIALING)],
)
def test_safe_stripe_status(status: object, expected: StripeStatus | None) -> None:
    from mountaineer_billing.daemons.materialize_subscriptions import safe_stripe_status

    assert safe_stripe_status(status) == expected


@pytest.mark.parametrize("paid", [True, False])
def test_legacy_invoice_uses_paid_flag(paid: bool) -> None:
    from mountaineer_billing.daemons.materialize_subscriptions import invoice_is_paid
    from mountaineer_billing.stripe.v2025_02_24_acacia.models import (
        InvoiceModel as AcaciaInvoice,
    )

    assert invoice_is_paid(AcaciaInvoice.model_construct(paid=paid)) is paid


@pytest.mark.asyncio
async def test_absent_payloads_have_no_billing_effect() -> None:
    from mountaineer_billing.daemons.materialize_subscriptions import (
        invoice_is_paid,
        subscription_period_end,
        subscription_period_start,
    )

    context = LoadMaterializationContextResponse(
        stripe_customer_id="cus_empty",
        user_id=uuid4(),
        checkout_sessions=[None],
        subscriptions=[None],
        invoices=[None],
    )
    assert not invoice_is_paid(None)
    assert subscription_period_start(None) is subscription_period_end(None) is None
    assert context.validated_prepaid_terms(None) is None
    state = await build_materialized_subscription_state(context)
    assert not state.payments and not state.resource_access
    assert not state.subscriptions and not state.checkout_sessions
