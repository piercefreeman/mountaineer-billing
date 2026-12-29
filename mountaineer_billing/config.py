from collections.abc import Mapping, Sequence
from typing import Self

from pydantic import BaseModel, Field, model_validator
from pydantic_settings import BaseSettings

from mountaineer_billing import models
from mountaineer_billing.products import (
    MeteredDefinition,
    MeteredIDBase,
    Price,
    ProductBase,
)


class BillingModels(BaseModel):
    USER: type[models.UserBillingMixin] = models.UserBillingMixin
    PRODUCT_PRICE: type[models.ProductPrice] = models.ProductPrice
    RESOURCE_ACCESS: type[models.ResourceAccess] = models.ResourceAccess
    SUBSCRIPTION: type[models.Subscription] = models.Subscription
    METERED_USAGE: type[models.MeteredUsage] = models.MeteredUsage
    USAGE_OPERATION: type[models.UsageOperation] | None = None
    AUTO_REFILL: type[models.AutoRefill] | None = None
    REFILL_PAYMENT: type[models.RefillPayment] | None = None
    PAYMENT: type[models.Payment] = models.Payment
    CHECKOUT_SESSION: type[models.CheckoutSession] = models.CheckoutSession
    STRIPE_EVENT: type[models.StripeEvent] = models.StripeEvent
    STRIPE_OBJECT: type[models.StripeObject] = models.StripeObject
    PROJECTION_STATE: type[models.BillingProjectionState] = (
        models.BillingProjectionState
    )

    @model_validator(mode="after")
    def check_refill_models(self) -> Self:
        if (self.AUTO_REFILL is None) != (self.REFILL_PAYMENT is None):
            raise ValueError("Configure AUTO_REFILL and REFILL_PAYMENT together")
        return self


class BillingConfig(BaseSettings):
    STRIPE_API_KEY: str
    # Signing secret used to verify incoming Stripe webhook payloads.
    STRIPE_WEBHOOK_SECRET: str

    BILLING_MODELS: BillingModels = Field(default_factory=BillingModels)
    BILLING_METERED: Mapping[MeteredIDBase, MeteredDefinition]
    BILLING_PRODUCTS: Sequence[ProductBase]

    def offer(self, product_id: str, price_id: str) -> tuple[ProductBase, Price]:
        for product in self.BILLING_PRODUCTS:
            if product.id == product_id:
                for price in product.prices:
                    if price.id == price_id:
                        return product, price
        raise ValueError(
            f"Product {product_id} and price {price_id} are not defined in the billing configuration"
        )

    @property
    def stripe_configured(self) -> bool:
        return bool(self.STRIPE_API_KEY and self.STRIPE_WEBHOOK_SECRET)

    @model_validator(mode="after")
    def metered_ids_have_definitions(self) -> Self:
        if len({product.id for product in self.BILLING_PRODUCTS}) != len(
            self.BILLING_PRODUCTS
        ):
            raise ValueError("Duplicate product ID in BILLING_PRODUCTS")
        all_metered_ids = {
            metered_id
            for product in self.BILLING_PRODUCTS
            for metered_id in product.get_all_metered_ids()
        }

        configured_ids = set(self.BILLING_METERED)
        if all_metered_ids != configured_ids:
            missing_ids = all_metered_ids - configured_ids
            additional_ids = configured_ids - all_metered_ids
            raise ValueError(
                "All metered IDs in products should have definitions in BILLING_METERED\n"
                f"Missing IDs: {missing_ids}\n"
                f"Additional IDs: {additional_ids}"
            )

        return self
