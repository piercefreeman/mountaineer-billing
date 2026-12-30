from typing import Any

import stripe

from mountaineer_billing.__tests__ import conf_models as models


def advertised_catalog() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    products = [
        dict(
            id="prod_gold",
            name="Gold",
            metadata={"internal_id": models.ProductID.SUBSCRIPTION_GOLD},
        ),
        dict(
            id="prod_pack",
            name="50 Credits",
            metadata={"internal_id": models.ProductID.ONEOFF_50_ITEMS},
        ),
    ]
    prices = [
        dict(
            product="prod_gold",
            unit_amount=2999,
            currency="usd",
            recurring=dict(interval="month", interval_count=1, usage_type="licensed"),
            metadata=dict(
                internal_product_id=models.ProductID.SUBSCRIPTION_GOLD,
                internal_price_id="DEFAULT",
                internal_frequency="MONTH",
            ),
        ),
        dict(
            product="prod_pack",
            unit_amount=1999,
            currency="usd",
            metadata=dict(
                internal_product_id=models.ProductID.ONEOFF_50_ITEMS,
                internal_price_id="DEFAULT",
                internal_frequency="ONETIME",
            ),
        ),
    ]
    return products, prices


def build_price(*, stripe_price_id: str = "price_test") -> stripe.Price:
    _, prices = advertised_catalog()
    return stripe.Price.construct_from(
        {
            **prices[0],
            "object": "price",
            "id": stripe_price_id,
            "product": "prod_test",
            "active": True,
            "billing_scheme": "per_unit",
            "created": 1,
            "livemode": False,
            "type": "recurring",
        },
        key="test_stripe_key",
    )
