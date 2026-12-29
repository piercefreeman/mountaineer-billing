from iceaxe.mountaineer import DatabaseConfig
from pydantic_settings import SettingsConfigDict

from mountaineer import ConfigBase
from mountaineer_auth import AuthConfig, models as auth_models

from mountaineer_billing import models
from mountaineer_billing.config import BillingConfig
from mountaineer_billing.products import (
    CountDownMeteredAllocation,
    LicensedProduct,
    MeteredDefinition,
    MeteredIDBase,
    Price,
    PriceBillingInterval,
    PriceIDBase,
    ProductIDBase,
    RollupType,
)

#
# Billing
#


class AppConfig(ConfigBase, AuthConfig, BillingConfig, DatabaseConfig):
    model_config = SettingsConfigDict(env_file=".env.test")


class PriceID(PriceIDBase):
    DEFAULT = "DEFAULT"


class ProductID(ProductIDBase):
    SUBSCRIPTION_SILVER = "SUBSCRIPTION_SILVER"
    SUBSCRIPTION_GOLD = "SUBSCRIPTION_GOLD"
    ONEOFF_50_ITEMS = "ONEOFF_50_ITEMS"


class MeteredID(MeteredIDBase):
    ITEM_GENERATION = "ITEM_GENERATION"
    STORAGE = "STORAGE"


class User(models.UserBillingMixin, auth_models.UserAuthMixin):
    pass


class VerificationState(auth_models.VerificationState):
    pass


class ResourceAccess(models.ResourceAccess[ProductID]):
    pass


class Subscription(models.Subscription):
    pass


class MeteredUsage(models.MeteredUsage[MeteredID]):
    pass


class UsageOperation(models.UsageOperation[MeteredID]):
    pass


class Payment(models.Payment):
    pass


class ProductPrice(models.ProductPrice[ProductID, PriceID]):
    pass


class CheckoutSession(models.CheckoutSession):
    pass


class StripeEvent(models.StripeEvent):
    pass


class StripeObject(models.StripeObject):
    pass


class BillingProjectionState(models.BillingProjectionState):
    pass


BILLING_PRODUCTS = [
    LicensedProduct(
        id=ProductID.SUBSCRIPTION_GOLD,
        name="Gold",
        entitlements=[
            CountDownMeteredAllocation(
                asset=MeteredID.ITEM_GENERATION,
                quantity=20,
            ),
        ],
        prices=[
            Price(
                id=PriceID.DEFAULT,
                cost=2999,
                frequency=PriceBillingInterval.MONTH,
            )
        ],
    ),
    LicensedProduct(
        id=ProductID.ONEOFF_50_ITEMS,
        name="50 Credits",
        entitlements=[
            CountDownMeteredAllocation(
                asset=MeteredID.ITEM_GENERATION,
                quantity=50,
            )
        ],
        prices=[
            Price(
                id=PriceID.DEFAULT,
                cost=1999,
                frequency=PriceBillingInterval.ONETIME,
            )
        ],
    ),
]

BILLING_METERED: dict[MeteredIDBase, MeteredDefinition] = {
    MeteredID.ITEM_GENERATION: MeteredDefinition(
        usage_rollup=RollupType.AGGREGATE,
    )
}


class AutoRefill(models.AutoRefill[MeteredID]):
    pass


class RefillPayment(models.RefillPayment[MeteredID]):
    pass
