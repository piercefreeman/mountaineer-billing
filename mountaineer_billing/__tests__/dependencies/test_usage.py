from datetime import UTC, datetime, timedelta

import pytest
from fastapi import Request
from freezegun import freeze_time
from iceaxe import DBConnection
from iceaxe.mountaineer import DatabaseDependencies

from mountaineer.dependencies import get_function_dependencies

from mountaineer_billing import dependencies as BillingDependencies
from mountaineer_billing.__tests__ import conf_models as models
from mountaineer_billing.dependencies.usage import (
    closest_billing_start,
    get_user_metered_usage_cycle,
)
from mountaineer_billing.products import MeteredDefinition, RollupType


@pytest.mark.asyncio
@freeze_time("2024-07-28")
async def test_usage_is_scoped_to_account_meter_and_billing_cycle(
    config: models.AppConfig,
    user: models.User,
    other_user: models.User,
    mock_request: Request,
    db_connection: DBConnection,
) -> None:
    items, storage = models.MeteredID.ITEM_GENERATION, models.MeteredID.STORAGE
    # A long-running grant renews on the 13th, including usage on July 13.
    await db_connection.insert(
        [
            models.ResourceAccess(
                started_datetime=datetime(2024, 6, 13, tzinfo=UTC),
                product_id=models.ProductID.SUBSCRIPTION_GOLD,
                user_id=user.id,
            )
        ]
    )
    await db_connection.insert(
        [
            models.MeteredUsage(
                user_id=owner.id,
                metered_id=meter,
                metered_usage=amount,
                metered_date=datetime(2024, 7, day, tzinfo=UTC).date(),
            )
            for owner, meter, day, amount in [
                (user, items, 12, 10),
                (user, items, 13, 5),
                (user, storage, 13, 7),
                (other_user, items, 13, 80),
            ]
        ]
    )
    async with get_function_dependencies(
        callable=BillingDependencies.get_user_metered_usage,
        request=mock_request,
        dependency_overrides={
            DatabaseDependencies.get_db_connection: lambda: db_connection
        },
    ) as values:
        assert values["cycle"] == {items: 5}
        assert values["all_time"] == {items: 15, storage: 7}
        assert all(isinstance(total, int) for total in values["all_time"].values())
        values["config"] = config.model_copy(
            update={
                "BILLING_METERED": {
                    items: MeteredDefinition(usage_rollup=RollupType.CURRENT_CYCLE),
                    storage: MeteredDefinition(usage_rollup=RollupType.AGGREGATE),
                }
            }
        )
        assert BillingDependencies.get_user_metered_usage(**values) == {
            items: 5,
            storage: 7,
        }


@pytest.mark.parametrize(
    "original_payment_date, simulated_today, expected_result",
    [
        # Standard cases
        (datetime(2023, 1, 15), datetime(2023, 8, 7), datetime(2023, 7, 15)),
        (datetime(2023, 1, 1), datetime(2023, 8, 1), datetime(2023, 8, 1)),
        (datetime(2023, 1, 31), datetime(2023, 8, 5), datetime(2023, 7, 31)),
        (datetime(2023, 1, 15), datetime(2023, 1, 15), datetime(2023, 1, 15)),
        (datetime(2023, 1, 1), datetime(2024, 3, 1), datetime(2024, 3, 1)),
        # Non-leap year February
        (datetime(2023, 1, 30), datetime(2023, 3, 5), datetime(2023, 2, 28)),
        # Leap year February
        (datetime(2023, 1, 29), datetime(2024, 3, 5), datetime(2024, 2, 29)),
        # Was assigned on the 30th now it's Feb. The month previous clock
        # is still running until the last day of the month.
        (datetime(2023, 1, 30), datetime(2023, 2, 27), datetime(2023, 1, 30)),
        (datetime(2023, 1, 30), datetime(2023, 2, 28), datetime(2023, 2, 28)),
    ],
)
def test_closest_billing_start(
    original_payment_date: datetime,
    simulated_today: datetime,
    expected_result: datetime,
) -> None:
    with freeze_time(simulated_today):
        result = closest_billing_start(original_payment_date)
        assert result == expected_result


def test_unknown_rollup_cannot_silently_drop_usage(config: models.AppConfig) -> None:
    meter = models.MeteredID.ITEM_GENERATION
    definition = config.BILLING_METERED[meter].model_copy(
        update={"usage_rollup": "UNKNOWN"}
    )
    config = config.model_copy(update={"BILLING_METERED": {meter: definition}})
    with pytest.raises(ValueError, match="Unknown rollup"):
        BillingDependencies.get_user_metered_usage(config, {meter: 5}, {meter: 15})


@pytest.mark.asyncio
async def test_only_known_meters_in_the_grant_window_count_towards_cycle(
    config: models.AppConfig, user: models.User, db_connection: DBConnection
) -> None:
    meter = models.MeteredID.ITEM_GENERATION
    start = datetime(2026, 1, 2, tzinfo=UTC)
    resources = [
        models.ResourceAccess(
            user_id=user.id,
            product_id=models.ProductID.SUBSCRIPTION_GOLD,
            started_datetime=start,
            ended_datetime=start + timedelta(days=1),
        ),
        models.ResourceAccess(
            user_id=user.id,
            product_id=models.ProductID.SUBSCRIPTION_SILVER,
            started_datetime=None,
        ),
    ]
    await db_connection.insert(
        [
            models.MeteredUsage(
                user_id=user.id,
                metered_id=meter,
                metered_date=start.date() + timedelta(days=offset),
                metered_usage=amount,
            )
            for offset, amount in [(-1, 1), (0, 2), (1, 4), (2, 8)]
        ]
    )
    assert await get_user_metered_usage_cycle(
        config, resources, db_connection, user
    ) == {meter: 6}
