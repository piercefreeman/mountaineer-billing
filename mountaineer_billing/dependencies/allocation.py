from collections import defaultdict
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal

from fastapi import Depends
from iceaxe import DBConnection, column, or_, select
from iceaxe.mountaineer import DatabaseDependencies
from pydantic import BaseModel

from mountaineer.dependencies import CoreDependencies
from mountaineer_auth import AuthDependencies

from mountaineer_billing import models
from mountaineer_billing.config import BillingConfig
from mountaineer_billing.products import (
    LicensedProduct,
    MeteredIDBase,
)


async def get_user_resources(
    config: BillingConfig = Depends(
        CoreDependencies.get_config_with_type(BillingConfig)
    ),
    db_connection: DBConnection = Depends(DatabaseDependencies.get_db_connection),
    user: models.UserBillingMixin = Depends(AuthDependencies.require_valid_user),
) -> list[models.ResourceAccess]:
    resource = config.BILLING_MODELS.RESOURCE_ACCESS
    end = column(resource.ended_datetime)
    resource_query = select(resource).where(
        resource.user_id == user.id,
        or_(end.is_(None), end > datetime.now(UTC)),
    )
    return await db_connection.exec(resource_query)


class CapacityAllocation(BaseModel):
    # Once a value is billed to a perpetual metered type, it is not reset
    # It is drawn down over time until it reaches zero
    perpetual: int = 0

    # Variable quota resets at the start of each billing cycle
    variable: int = 0

    @property
    def total(self) -> int:
        return self.perpetual + self.variable


def get_user_allocation_metered(
    config: BillingConfig = Depends(
        CoreDependencies.get_config_with_type(BillingConfig)
    ),
    resources: Sequence[models.ResourceAccess] = Depends(get_user_resources),
) -> dict[MeteredIDBase, CapacityAllocation]:
    """Sum renewable and permanent grants separately for each meter."""
    products = {
        product.id: product
        for product in config.BILLING_PRODUCTS
        if isinstance(product, LicensedProduct)
    }
    perpetual: defaultdict[str, Decimal] = defaultdict(Decimal)
    variable: defaultdict[MeteredIDBase, Decimal] = defaultdict(Decimal)
    for resource in resources:
        if resource.prepaid_units is not None:
            for meter, units in resource.prepaid_units.items():
                perpetual[meter] += units
            continue
        product = products.get(resource.product_id)
        if product is None:
            continue
        allocation = perpetual if resource.is_perpetual else variable
        # Truncate once per meter. Binary floats can turn 58% of 50 into 28.
        fraction = Decimal(str(resource.prorated_usage))
        for entitlement in product.entitlements:
            allocation[entitlement.asset] += fraction * entitlement.quantity

    return {
        meter: CapacityAllocation(
            perpetual=int(perpetual[meter]), variable=int(variable[meter])
        )
        for meter in config.BILLING_METERED
    }
