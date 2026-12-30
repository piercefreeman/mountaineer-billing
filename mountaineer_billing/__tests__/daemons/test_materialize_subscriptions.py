from __future__ import annotations

from uuid import uuid4

import pytest

from mountaineer_billing.__tests__.daemons.payloads import (
    build_invoice_payload,
    build_one_time_price,
)
from mountaineer_billing.daemons.materialize_subscriptions import (
    LoadMaterializationContextResponse,
    build_materialized_subscription_state,
    invoice_line_price,
)
from mountaineer_billing.enums import StripeStatus
from mountaineer_billing.stripe.v2025_02_24_acacia.models import LineItem as AcaciaLine
from mountaineer_billing.stripe.v2025_03_31_basil.models import LineItem as BasilLine
from mountaineer_billing.stripe.v2026_03_25_dahlia.models import (
    InvoiceModel,
)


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
@pytest.mark.parametrize("quantity, paid, ratio", [(1, 2000, 1.0), (2, 3000, 0.75)])
async def test_modern_invoice_links_the_subscription_and_prices_each_unit(
    quantity: int,
    paid: int,
    ratio: float,
) -> None:
    template, customer = build_invoice_payload()
    assert customer is not None
    raw = template.model_dump(mode="json")
    raw.update(
        status="paid",
        amount_paid=paid,
        amount_due=paid,
        total=paid,
        subtotal=2000 * quantity,
    )
    price = build_one_time_price(
        price_id="price_test", product_id="prod_test", unit_amount=2000
    )
    raw["lines"]["data"] = [
        dict(
            id="il_test",
            object="line_item",
            amount=paid,
            currency="usd",
            discountable=True,
            discounts=[],
            livemode=False,
            metadata={},
            parent=dict(
                type="subscription_item_details",
                subscription_item_details=dict(
                    proration=False,
                    subscription="sub_test",
                    subscription_item="si_test",
                ),
            ),
            period=dict(start=1, end=2),
            quantity=quantity,
            subtotal=2000 * quantity,
            pricing=dict(
                type="price_details",
                unit_amount_decimal="2000",
                price_details=dict(
                    price=price.model_dump(mode="json"), product="prod_test"
                ),
            ),
        )
    ]
    context = LoadMaterializationContextResponse(
        stripe_customer_id=customer,
        user_id=uuid4(),
        invoices=[InvoiceModel.model_validate(raw)],
    )
    state = await build_materialized_subscription_state(context)
    [payment] = state.payments
    assert payment.paid_amount == paid
    assert payment.total_price_amount == 2000 * quantity
    assert payment.price_ratio == pytest.approx(ratio)
    assert payment.stripe_customer_id == customer
    assert payment.stripe_invoice_id == "in_test"
    assert payment.stripe_price_id == "price_test"
    assert payment.stripe_subscription_id == "sub_test"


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
