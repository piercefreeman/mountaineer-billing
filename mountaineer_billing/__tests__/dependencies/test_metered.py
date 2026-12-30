import asyncio
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import patch
from uuid import UUID, uuid4

import asyncpg
import pytest
from fastapi import Request
from iceaxe import DBConnection, select
from iceaxe.mountaineer import DatabaseDependencies

from mountaineer import Depends
from mountaineer.dependencies import get_function_dependencies
from mountaineer_auth import AuthDependencies

from mountaineer_billing import (
    MeteredDefinition,
    Prepaid,
    RollupType,
    UsageAlreadyRecorded,
)
from mountaineer_billing.__tests__ import conf_models as models
from mountaineer_billing.dependencies.metered import (
    CapacityAllocation,
    get_user_allocation_metered,
    record_metered_usage,
)
from mountaineer_billing.metered import metered_atomic_increase


@pytest.mark.parametrize(
    "variable, perpetual, units, expected",
    [
        (0, 5, 2, (0, 2)),
        (5, 0, 2, (2, 0)),
        (5, 5, 2, (2, 0)),
        (5, 5, 8, (5, 3)),
        (5, 5, 20, (15, 5)),  # Overage stays variable.
        (5, 5, -20, (-20, 0)),  # Refunds never create permanent credits.
    ],
)
def test_split_debit_spends_renewable_quota_first(
    variable: int,
    perpetual: int,
    units: int,
    expected: tuple[int, int],
) -> None:
    debit = CapacityAllocation(variable=variable, perpetual=perpetual).split_debit(
        units
    )
    assert (debit.variable, debit.perpetual) == expected


@pytest.mark.asyncio
async def test_split_debit_and_refund_through_billing_dependencies(
    mock_request: Request, user: models.User, db_connection: DBConnection
) -> None:
    await db_connection.insert(
        [
            models.ResourceAccess(
                user_id=user.id,
                started_datetime=None,
                product_id=product,
                is_perpetual=product == models.ProductID.ONEOFF_50_ITEMS,
            )
            for product in (
                models.ProductID.SUBSCRIPTION_GOLD,
                models.ProductID.ONEOFF_50_ITEMS,
            )
        ]
    )
    for units, expected in [(23, {False: 20, True: 3}), (-4, {False: 16, True: 3})]:
        dependency = record_metered_usage(models.MeteredID.ITEM_GENERATION, units)
        async with get_function_dependencies(
            callable=dependency,
            request=mock_request,
            dependency_overrides={
                DatabaseDependencies.get_db_connection: lambda: db_connection
            },
        ) as values:
            async with asynccontextmanager(dependency)(**values):
                pass
        rows = await db_connection.exec(select(models.MeteredUsage))
        assert {row.is_perpetual: row.metered_usage for row in rows} == expected


@pytest.mark.asyncio
async def test_metered_retry_claims_the_whole_debit_once(
    config: models.AppConfig, user: models.User, db_connection: DBConnection
) -> None:
    meter = models.MeteredID.ITEM_GENERATION
    operation_id = uuid4()

    def spend(key: UUID) -> AbstractAsyncContextManager[bool]:
        dependency = record_metered_usage(meter, 8, operation_id=key)
        return asynccontextmanager(dependency)(
            user=user,
            countdown_allocation={meter: CapacityAllocation(variable=5, perpetual=5)},
            config=config,
            db_config=config,
        )

    with pytest.raises(RuntimeError, match="abort"):
        async with spend(operation_id):
            raise RuntimeError("abort")

    async def attempt() -> bool:
        try:
            async with spend(operation_id):
                return True
        except UsageAlreadyRecorded:
            return False

    assert sorted(await asyncio.gather(attempt(), attempt())) == [False, True]
    async with spend(uuid4()):
        pass
    rows = await db_connection.exec(select(models.MeteredUsage))
    assert len(rows) == 2
    # The two committed actions use 5 renewable and 5 permanent units.
    # The remaining 6 are overage, which the recorder tracks as variable.
    assert {row.is_perpetual: row.metered_usage for row in rows} == {False: 11, True: 5}


@pytest.mark.asyncio
async def test_concurrent_debits_share_the_remaining_monthly_quota(
    config: models.AppConfig, user: models.User, db_connection: DBConnection
) -> None:
    meter = models.MeteredID.ITEM_GENERATION
    config = config.model_copy(
        update={
            "BILLING_METERED": {
                meter: MeteredDefinition(usage_rollup=RollupType.CURRENT_CYCLE)
            }
        }
    )
    now = datetime.now(UTC)
    previous = now - timedelta(days=40)
    grants = [
        models.ResourceAccess(
            user_id=user.id,
            started_datetime=previous,
            product_id=product,
            is_perpetual=perpetual,
        )
        for product, perpetual in (
            (models.ProductID.SUBSCRIPTION_GOLD, False),
            (models.ProductID.ONEOFF_50_ITEMS, True),
        )
    ]
    await db_connection.insert(grants)
    await db_connection.insert(
        [
            models.MeteredUsage(
                user_id=user.id,
                metered_date=previous.date(),
                metered_id=meter,
                metered_usage=units,
                is_perpetual=perpetual,
            )
            for units, perpetual in ((20, False), (49, True))
        ]
    )
    allocation = get_user_allocation_metered(config, grants)

    def spend() -> AbstractAsyncContextManager[bool]:
        record = record_metered_usage(meter, 7, operation_id=uuid4())
        return asynccontextmanager(record)(
            user=user, countdown_allocation=allocation, config=config, db_config=config
        )

    async def compete() -> None:
        async with spend():
            pass

    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
        async with spend():
            tasks.create_task(compete())
            tasks.create_task(compete())
            # Keep the first debit uncommitted until both other sessions queue.
            while not await db_connection.conn.fetchval(
                """SELECT count(*) = 2 FROM pg_locks
                   WHERE locktype = 'advisory' AND NOT granted
                   AND database = (SELECT oid FROM pg_database WHERE datname = current_database())"""
            ):
                await asyncio.sleep(0)
    rows = await db_connection.exec(
        select(models.MeteredUsage).where(
            models.MeteredUsage.metered_date > previous.date()
        )
    )
    assert {row.is_perpetual: row.metered_usage for row in rows} == {False: 20, True: 1}
    assert await Prepaid(config, db_connection, user, meter).balance() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure_type",
    ["user", "server_variable", "server_perpetual", "user_db"],
)
async def test_record_metered_usage_failures(
    mock_request: Request,
    failure_type: str,
    user: models.User,
    db_connection: DBConnection,
) -> None:
    """A failed split debit must leave neither usage nor a committed retry key."""
    meter = models.MeteredID.ITEM_GENERATION
    allocation = CapacityAllocation(perpetual=5, variable=5)

    async def mock_metered_atomic_increase(*, is_perpetual: bool, **kwargs: Any) -> int:
        if failure_type == ("server_perpetual" if is_perpetual else "server_variable"):
            raise ValueError(failure_type)
        return await metered_atomic_increase(is_perpetual=is_perpetual, **kwargs)

    async def mock_user_function(
        metered_usage: bool = Depends(
            record_metered_usage(meter, 8, operation_id=uuid4())
        ),
        db_connection: DBConnection = Depends(DatabaseDependencies.get_db_connection),
    ) -> None:
        if failure_type == "user":
            raise ValueError(failure_type)
        if failure_type == "user_db":
            await db_connection.insert([user.model_copy()])

    expected_error = (
        pytest.raises(asyncpg.exceptions.UniqueViolationError)
        if failure_type == "user_db"
        else pytest.raises(ValueError, match=f"^{failure_type}$")
    )
    with (
        patch(
            "mountaineer_billing.dependencies.metered.metered_atomic_increase",
            side_effect=mock_metered_atomic_increase,
        ),
        expected_error,
    ):
        async with get_function_dependencies(
            callable=mock_user_function,
            request=mock_request,
            dependency_overrides={
                AuthDependencies.require_valid_user: lambda: user,
                get_user_allocation_metered: lambda: {meter: allocation},
            },
        ) as values:
            await mock_user_function(**values)

    assert await db_connection.exec(select(models.MeteredUsage)) == []
    assert await db_connection.exec(select(models.UsageOperation)) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("undated", [False, True])
async def test_cycle_and_debit_use_only_grants_for_this_meter(
    user: models.User,
    config: models.AppConfig,
    db_connection: DBConnection,
    undated: bool,
) -> None:
    from freezegun import freeze_time

    from mountaineer_billing.dependencies.allocation import get_user_resources
    from mountaineer_billing.dependencies.usage import get_user_metered_usage_cycle

    meter = models.MeteredID.ITEM_GENERATION
    other = models.MeteredID.STORAGE
    silver = models.LicensedProduct(
        id=models.ProductID.SUBSCRIPTION_SILVER,
        name="Storage",
        entitlements=[models.CountDownMeteredAllocation(asset=other, quantity=5)],
    )
    cycle = MeteredDefinition(usage_rollup=RollupType.CURRENT_CYCLE)
    config = config.model_copy(
        update={
            "BILLING_PRODUCTS": [*config.BILLING_PRODUCTS, silver],
            "BILLING_METERED": {meter: cycle, other: cycle},
        }
    )
    now = datetime(2026, 3, 29, tzinfo=UTC)
    grants = [
        models.ResourceAccess(
            user_id=user.id,
            product_id=models.ProductID.SUBSCRIPTION_GOLD,
            started_datetime=None if undated else now.replace(day=19),
        ),
        models.ResourceAccess(
            user_id=user.id,
            product_id=models.ProductID.ONEOFF_50_ITEMS,
            started_datetime=None,
            is_perpetual=True,
        ),
    ]
    if not undated:
        grants.append(
            models.ResourceAccess(
                user_id=user.id,
                product_id=models.ProductID.SUBSCRIPTION_SILVER,
                started_datetime=now.replace(day=2),
            )
        )
    await db_connection.insert(grants)
    await db_connection.insert(
        [
            models.MeteredUsage(
                user_id=user.id,
                metered_id=meter,
                metered_date=now.date().replace(day=18),
                metered_usage=20,
            )
        ]
    )
    with freeze_time(now, real_asyncio=True):
        resources = await get_user_resources(config, db_connection, user)
        totals = await get_user_metered_usage_cycle(
            config, resources, db_connection, user
        )
        allocation = get_user_allocation_metered(config, resources)
        async with asynccontextmanager(record_metered_usage(meter, 1))(
            user, allocation, config, config
        ):
            pass
        [debit] = await db_connection.exec(
            select(models.MeteredUsage).where(
                models.MeteredUsage.metered_date == now.date()
            )
        )
    # An undated renewable grant has no known reset. Count all its usage.
    assert (totals.get(meter, 0), debit.is_perpetual) == (20 if undated else 0, undated)
