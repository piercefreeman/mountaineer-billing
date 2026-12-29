"""
Classes to define in code the different products and pricing that should be
available to clients. We will sync these to Stripe to generate your products.

"""

from abc import ABC, abstractmethod
from enum import StrEnum
from typing import Annotated

from pydantic import BaseModel, Field, StringConstraints, field_validator

from mountaineer_billing.enums import PriceBillingInterval, RollupType


class ProductIDBase(StrEnum):
    """
    For user-override with their own product offerings. Each unique product offering
    (whether one-time, billed monthly, or metered) should be defined here.

    """

    pass


class PriceIDBase(StrEnum):
    """
    Price IDs only have to be unique given a (ProductID, PriceID) pair. These are typically
    split based on different regions (if you're multi-region).

    """

    pass


class MeteredIDBase(StrEnum):
    """
    For user-override with their own metered offerings. These are
    elements that should be counted over time, where resource counts
    (# hours of compute used, # articles written, etc) makes a difference.

    """

    pass


class CountUpMeteredAllocation(BaseModel):
    asset: MeteredIDBase

    model_config = {
        "extra": "forbid",
    }


class MeteredDefinition(BaseModel):
    """
    Provides metadata that parameterizes a MeteredID

    """

    # Defines how we count the user's usage against this metered type
    usage_rollup: RollupType


class CountDownMeteredAllocation(BaseModel):
    """
    Defines the resources that the user will be allocated every month

    """

    asset: MeteredIDBase

    # The quantity of the metered resource that the user is allocated. In
    # the case of one-off purchases, these will be the total amount of
    # credits purchased.
    quantity: int
    # None inherits the paid allowance. Zero reserves this meter for active plans.
    trial_quantity: int | None = Field(default=None, ge=0, strict=True)

    def units(self, *, trial: bool) -> int:
        return (
            self.trial_quantity
            if trial and self.trial_quantity is not None
            else self.quantity
        )

    model_config = {
        "extra": "forbid",
    }


CurrencyCode = Annotated[str, StringConstraints(strict=True, pattern=r"^[a-z]{3}$")]


class Price(BaseModel):
    """
    A static price that costs a certain amount of money at a certain interval.
    """

    # Makes it easier to establish products with only one price
    id: PriceIDBase

    # 100 = $1.00
    # For a regular LicensedProduct, this is the only price that the user will pay.
    # For a MeteredProduct, this is the price for each unit of the metered asset.
    cost: int = 0
    # Catalog input accepts either case. Stripe and stored amounts use lowercase.
    currency: Annotated[
        CurrencyCode, StringConstraints(pattern=r"^[A-Za-z]{3}$", to_lower=True)
    ] = "usd"
    frequency: PriceBillingInterval

    model_config = {
        "extra": "forbid",
        "validate_assignment": True,
    }


class ProductBase(BaseModel, ABC):
    # Internal ID; you should only have one product specification
    # per declared ID enum value
    id: ProductIDBase

    # Human readable name, displayed on the store
    name: str

    prices: list[Price] = []

    @field_validator("prices")
    @classmethod
    def unique_prices(cls, prices: list[Price]) -> list[Price]:
        if len({price.id for price in prices}) != len(prices):
            raise ValueError("Duplicate price ID within a product")
        return prices

    # A list of features that are included with this product, used for pricing
    # pages if generated automatically
    marketing_features: list[str] = []

    @field_validator("marketing_features")
    def validate_marketing_features(cls, value: list[str]) -> list[str]:
        # Each feature must be under 80 characters
        if any(len(feature) > 80 for feature in value):
            raise ValueError("Each feature must be under 80 characters")

        # Maximum of 15 features
        if len(value) > 15:
            raise ValueError("Maximum of 15 features are allowed")

        return value

    model_config = {
        "extra": "forbid",
    }

    @abstractmethod
    def get_all_metered_ids(self) -> set[MeteredIDBase]:
        pass


class LicensedProduct(ProductBase):
    """
    A product with an upfront cost.
    """

    # If this product grants access to a certain set of metered assets,
    # list them here
    entitlements: list[CountDownMeteredAllocation] = []

    def get_all_metered_ids(self) -> set[MeteredIDBase]:
        return {entitlement.asset for entitlement in self.entitlements}


class MeteredProduct(ProductBase):
    """
    A product with no upfront cost, but bills based on usage.
    """

    # Start at 0, bill up as the user uses the metered asset
    # We assume that all prices for this product are linked to this
    # given metered type
    entitlement: CountUpMeteredAllocation

    def get_all_metered_ids(self) -> set[MeteredIDBase]:
        return {self.entitlement.asset}
