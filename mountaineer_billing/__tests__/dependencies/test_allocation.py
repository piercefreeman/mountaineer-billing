from collections.abc import Callable
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from fastapi import Request
from iceaxe import DBConnection
from iceaxe.mountaineer import DatabaseDependencies

from mountaineer.dependencies import get_function_dependencies
from mountaineer_auth import AuthDependencies

from mountaineer_billing import dependencies as BillingDependencies
from mountaineer_billing.__tests__ import conf_models as models
from mountaineer_billing.exceptions import ResourceExhausted


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "has_used, should_raise",
    [
        (49, False),
        (50, True),
        (51, True),
    ],
)
async def test_verify_capacity(
    user: models.User,
    mock_request: Request,
    db_connection: DBConnection,
    has_used: int,
    should_raise: bool,
) -> None:
    resource_access_grant = models.ResourceAccess(
        started_datetime=datetime.now(UTC),
        is_perpetual=True,
        stripe_price_id=None,
        stripe_product_id=None,
        stripe_subscription_id=None,
        product_id=models.ProductID.ONEOFF_50_ITEMS,
        user_id=user.id,
    )
    await db_connection.insert([resource_access_grant])

    overrides: dict[Callable[..., object], Callable[..., object]] = {
        DatabaseDependencies.get_db_connection: lambda: db_connection,
        AuthDependencies.require_valid_user: lambda: user,
    }

    verify_fn = BillingDependencies.verify_capacity(models.MeteredID.ITEM_GENERATION)
    async with get_function_dependencies(
        callable=verify_fn,
        request=mock_request,
        dependency_overrides=overrides,
    ) as values:
        assert verify_fn(**values)

    # If we use up the 50 items, we should no longer have capacity
    metered_usage = models.MeteredUsage(
        metered_id=models.MeteredID.ITEM_GENERATION,
        metered_usage=has_used,
        metered_date=datetime.now(UTC).date(),
        user_id=user.id,
    )
    await db_connection.insert([metered_usage])

    async with get_function_dependencies(
        callable=verify_fn,
        request=mock_request,
        dependency_overrides=overrides,
    ) as values:
        if should_raise:
            with pytest.raises(ResourceExhausted):
                verify_fn(**values)
        else:
            verify_fn(**values)


@pytest.mark.parametrize("fractions, expected", [([0.58], 29), ([0.25, 0.25], 25)])
def test_prorated_grants_sum_before_truncation(
    config: models.AppConfig, fractions: list[float], expected: int
) -> None:
    user_id = uuid4()
    grants = [
        models.ResourceAccess(
            started_datetime=None,
            user_id=user_id,
            product_id=models.ProductID.ONEOFF_50_ITEMS,
            prorated_usage=fraction,
            is_perpetual=True,
        )
        for fraction in fractions
    ]
    allocation = BillingDependencies.get_user_allocation_metered(config, grants)
    assert allocation[models.MeteredID.ITEM_GENERATION].perpetual == expected


@pytest.mark.asyncio
async def test_grant_is_valid_from_start_until_exclusive_end(
    config: models.AppConfig, db_connection: DBConnection, user: models.User
) -> None:
    from datetime import timedelta

    from freezegun import freeze_time

    start = datetime(2026, 3, 21, tzinfo=UTC)
    await db_connection.insert(
        [
            models.ResourceAccess(
                user_id=user.id,
                product_id=models.ProductID.ONEOFF_50_ITEMS,
                is_perpetual=True,
                started_datetime=start,
                ended_datetime=start + timedelta(seconds=2),
            )
        ]
    )
    for seconds, active in [(-1, False), (0, True), (1, True), (2, False), (3, False)]:
        with freeze_time(start + timedelta(seconds=seconds), real_asyncio=True):
            resources = await BillingDependencies.get_user_resources(
                config, db_connection, user
            )
            assert bool(resources) == active
