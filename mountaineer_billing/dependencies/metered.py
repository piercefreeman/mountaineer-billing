from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Protocol
from uuid import UUID

import asyncpg
from fastapi import Depends
from iceaxe import DBConnection, func, select
from iceaxe.mountaineer import DatabaseConfig

from mountaineer.dependencies import CoreDependencies
from mountaineer_auth import AuthDependencies

from mountaineer_billing import models
from mountaineer_billing.config import BillingConfig
from mountaineer_billing.dependencies.allocation import (
    CapacityAllocation,
    get_user_allocation_metered,
    get_user_resources,
)
from mountaineer_billing.dependencies.usage import (
    cycle_usage_filter,
    get_user_metered_usage,
)
from mountaineer_billing.exceptions import ResourceExhausted
from mountaineer_billing.metered import claim_usage, lock_meter, metered_atomic_increase
from mountaineer_billing.products import MeteredIDBase, RollupType


class CapacityCheck(Protocol):
    def __call__(
        self,
        countdown_allocation: Mapping[MeteredIDBase, CapacityAllocation],
        metered_usage: Mapping[MeteredIDBase, int],
    ) -> bool: ...


class UsageRecorder(Protocol):
    # Keep asynccontextmanager from inferring an extra receiver in the callback.
    @staticmethod
    def __call__(
        user: models.UserBillingMixin,
        countdown_allocation: Mapping[MeteredIDBase, CapacityAllocation],
        config: BillingConfig,
        db_config: DatabaseConfig,
    ) -> AsyncIterator[bool]: ...


def verify_capacity(
    metered_type: MeteredIDBase,
    quantity_required: int = 1,
) -> CapacityCheck:
    def dependency(
        countdown_allocation: Mapping[MeteredIDBase, CapacityAllocation] = Depends(
            get_user_allocation_metered
        ),
        metered_usage: Mapping[MeteredIDBase, int] = Depends(get_user_metered_usage),
    ) -> bool:
        countdown_limit = countdown_allocation.get(metered_type, CapacityAllocation())
        usage = metered_usage.get(metered_type, 0)

        if usage + quantity_required > countdown_limit.total:
            raise ResourceExhausted(f"User has exceeded their {metered_type} limit")

        return True

    return dependency


@asynccontextmanager
async def new_database_session(config: DatabaseConfig) -> AsyncIterator[DBConnection]:
    conn = await asyncpg.connect(
        host=config.POSTGRES_HOST,
        port=config.POSTGRES_PORT,
        user=config.POSTGRES_USER,
        password=config.POSTGRES_PASSWORD,
        database=config.POSTGRES_DB,
    )
    try:
        yield DBConnection(conn)
    finally:
        await conn.close()


async def _remaining_capacity(
    db: DBConnection,
    config: BillingConfig,
    user: models.UserBillingMixin,
    meter: MeteredIDBase,
    limit: CapacityAllocation,
) -> CapacityAllocation:
    usage = config.BILLING_MODELS.METERED_USAGE
    query = select((usage.is_perpetual, func.sum(usage.metered_usage))).where(
        usage.user_id == user.id, usage.metered_id == meter
    )
    if config.BILLING_METERED[meter].usage_rollup == RollupType.CURRENT_CYCLE:
        resources = await get_user_resources(config, db, user)
        query = query.where(cycle_usage_filter(config, resources))
    used = dict(await db.exec(query.group_by(usage.is_perpetual)))
    return CapacityAllocation(
        variable=max(0, limit.variable - int(used.get(False, 0))),
        perpetual=max(0, limit.perpetual - int(used.get(True, 0))),
    )


def record_metered_usage(
    metered_id: MeteredIDBase,
    add_value: int,
    *,
    operation_id: UUID | None = None,
) -> UsageRecorder:
    """Record usage in a separate transaction that rolls back if the action fails.

    For retried jobs, build the dependency per job with its stable operation_id.
    A committed ID raises UsageAlreadyRecorded before yielding.
    """

    async def dependency(
        user: models.UserBillingMixin = Depends(AuthDependencies.require_valid_user),
        countdown_allocation: Mapping[MeteredIDBase, CapacityAllocation] = Depends(
            get_user_allocation_metered
        ),
        config: BillingConfig = Depends(
            CoreDependencies.get_config_with_type(BillingConfig)
        ),
        db_config: DatabaseConfig = Depends(
            CoreDependencies.get_config_with_type(DatabaseConfig)
        ),
    ) -> AsyncIterator[bool]:
        limit = countdown_allocation.get(metered_id, CapacityAllocation())
        async with (
            new_database_session(db_config) as db_connection,
            db_connection.transaction(),
        ):
            if limit.perpetual:
                await lock_meter(db_connection, user, metered_id)
            if operation_id is not None:
                await claim_usage(config, db_connection, user, metered_id, operation_id)

            # Use remaining renewable quota first. Overages and refunds stay variable.
            perpetual = 0
            if limit.perpetual and add_value > 0:
                remaining = await _remaining_capacity(
                    db_connection, config, user, metered_id, limit
                )
                perpetual = min(
                    max(0, add_value - remaining.variable), remaining.perpetual
                )
            variable = add_value - perpetual
            metered_date = datetime.now(UTC).date()
            for value, is_perpetual in ((variable, False), (perpetual, True)):
                if value:
                    await metered_atomic_increase(
                        user=user,
                        value=value,
                        metered_id=metered_id,
                        metered_date=metered_date,
                        is_perpetual=is_perpetual,
                        db_connection=db_connection,
                        config=config,
                    )

            yield True

    return dependency
