import pytest

from mountaineer_billing.__tests__ import conf_models as models
from mountaineer_billing.config import BillingConfig, BillingModels


def test_billing_models_accepts_nested_model_config() -> None:
    config = BillingConfig(
        STRIPE_API_KEY="",
        STRIPE_WEBHOOK_SECRET="",
        BILLING_PRODUCTS=models.BILLING_PRODUCTS,
        BILLING_METERED=models.BILLING_METERED,
        BILLING_MODELS=BillingModels(
            USER=models.User,
            PRODUCT_PRICE=models.ProductPrice,
            RESOURCE_ACCESS=models.ResourceAccess,
            SUBSCRIPTION=models.Subscription,
            METERED_USAGE=models.MeteredUsage,
            PAYMENT=models.Payment,
            CHECKOUT_SESSION=models.CheckoutSession,
            STRIPE_EVENT=models.StripeEvent,
            STRIPE_OBJECT=models.StripeObject,
            PROJECTION_STATE=models.BillingProjectionState,
        ),
    )

    assert config.BILLING_MODELS.USER is models.User
    assert config.BILLING_MODELS.PRODUCT_PRICE is models.ProductPrice
    assert config.BILLING_MODELS.PROJECTION_STATE is models.BillingProjectionState


def test_negative_trial_quota_is_invalid() -> None:
    with pytest.raises(ValueError, match="trial_quantity"):
        models.CountDownMeteredAllocation(
            asset=models.MeteredID.ITEM_GENERATION, quantity=20, trial_quantity=-1
        )


def test_duplicate_products_fail_before_sync() -> None:
    gold, pack = models.BILLING_PRODUCTS
    with pytest.raises(ValueError, match="Duplicate product"):
        BillingConfig(
            STRIPE_API_KEY="",
            STRIPE_WEBHOOK_SECRET="",
            BILLING_PRODUCTS=[gold, pack, gold],
            BILLING_METERED=models.BILLING_METERED,
        )


def test_duplicate_prices_fail_before_sync() -> None:
    gold, pack = models.BILLING_PRODUCTS
    with pytest.raises(ValueError, match="Duplicate price"):
        models.LicensedProduct(
            id=gold.id, name=gold.name, prices=[*gold.prices, *pack.prices]
        )


def test_catalog_currency_uses_stripe_spelling() -> None:
    price = models.Price(
        id=models.PriceID.DEFAULT,
        frequency=models.PriceBillingInterval.MONTH,
        currency="EuR",
    )
    assert price.currency == "eur"
    assert price.model_dump(mode="json")["currency"] == "eur"
    price.currency = "USD"
    assert price.currency == "usd"


@pytest.mark.parametrize("currency", ["", "us", "usdd", "u5d", " usd ", "Krw"])
def test_catalog_rejects_malformed_currency(currency: str) -> None:
    with pytest.raises(ValueError, match="currency"):
        models.Price(
            id=models.PriceID.DEFAULT,
            frequency=models.PriceBillingInterval.MONTH,
            currency=currency,
        )


@pytest.mark.parametrize(
    "tables",
    [{"AUTO_REFILL": models.AutoRefill}, {"REFILL_PAYMENT": models.RefillPayment}],
)
def test_refill_models_require_both_tables(tables: dict) -> None:
    with pytest.raises(ValueError, match="together"):
        BillingModels.model_validate(tables)


@pytest.mark.parametrize(
    "features, error",
    [
        (["a" * 80] * 15, None),
        (["a" * 81], "80 characters"),
        (["a"] * 16, "15 features"),
    ],
)
def test_catalog_marketing_limits(features: list[str], error: str | None) -> None:
    def product() -> models.LicensedProduct:
        return models.LicensedProduct(
            id=models.ProductID.SUBSCRIPTION_GOLD,
            name="Gold",
            marketing_features=features,
        )

    if error:
        with pytest.raises(ValueError, match=error):
            product()
    else:
        assert product().marketing_features == features


def test_metered_product_requires_matching_definition() -> None:
    from mountaineer_billing.products import CountUpMeteredAllocation, MeteredProduct

    product = MeteredProduct(
        id=models.ProductID.SUBSCRIPTION_SILVER,
        name="Silver",
        entitlement=CountUpMeteredAllocation(asset=models.MeteredID.STORAGE),
    )
    with pytest.raises(
        ValueError, match="Missing IDs: .*STORAGE.*\nAdditional IDs: .*ITEM_GENERATION"
    ):
        BillingConfig(
            STRIPE_API_KEY="",
            STRIPE_WEBHOOK_SECRET="",
            BILLING_PRODUCTS=[product],
            BILLING_METERED=models.BILLING_METERED,
        )
