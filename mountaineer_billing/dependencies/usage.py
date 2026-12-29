from calendar import monthrange
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta

from fastapi import Depends
from iceaxe import DBConnection, and_, column, func, or_, select
from iceaxe.mountaineer import DatabaseDependencies

from mountaineer.dependencies import CoreDependencies
from mountaineer_auth import AuthDependencies

from mountaineer_billing import models
from mountaineer_billing.config import BillingConfig
from mountaineer_billing.dependencies.allocation import (
    allocations_for,
    get_user_resources,
)
from mountaineer_billing.products import (
    MeteredIDBase,
    RollupType,
)


def closest_billing_start(original_payment_date: datetime) -> datetime:
    """Find the latest monthly billing date, clipping to the last day of short months."""
    today = datetime.now(UTC).date()

    def start_in_month(month: date) -> datetime:
        _, last_day = monthrange(month.year, month.month)
        return datetime(
            month.year, month.month, min(original_payment_date.day, last_day)
        )

    start = start_in_month(today)
    if start.date() > today:
        return start_in_month(today.replace(day=1) - timedelta(days=1))
    return start


def cycle_usage_filter(
    config: BillingConfig, resources: Sequence[models.ResourceAccess]
) -> bool:
    """Keep permanent debits across renewals and variable debits in active cycles."""
    usage = config.BILLING_MODELS.METERED_USAGE
    windows = []
    for resource in resources:
        if resource.is_perpetual:
            continue
        meters = [meter for meter, _ in allocations_for(config, resource)]
        if not meters:
            continue
        applies = column(usage.metered_id).in_(meters)
        start = resource.started_datetime
        end = resource.ended_datetime
        if start is None:
            # No known renewal date. Never silently forgive all variable usage.
            windows.append(applies)
        elif end is None:
            renewal = resource.quota_renews_at
            # A February 28 start can run through March 31. Keep the actual item period.
            if renewal and datetime.now(UTC) < renewal:
                cutoff = start.date()
            else:
                cutoff = closest_billing_start(renewal or start).date()
            windows.append(and_(applies, usage.metered_date >= cutoff))
        else:
            windows.append(
                and_(
                    applies,
                    usage.metered_date >= start.date(),
                    usage.metered_date <= end.date(),
                )
            )
    return or_(usage.is_perpetual == True, *windows)  # noqa: E712


async def get_user_metered_usage_cycle(
    config: BillingConfig = Depends(
        CoreDependencies.get_config_with_type(BillingConfig)
    ),
    resources: Sequence[models.ResourceAccess] = Depends(get_user_resources),
    db_connection: DBConnection = Depends(DatabaseDependencies.get_db_connection),
    user: models.UserBillingMixin = Depends(AuthDependencies.require_valid_user),
) -> dict[MeteredIDBase, int]:
    return await _usage_totals(
        config, db_connection, user, cycle_usage_filter(config, resources)
    )


async def get_user_metered_usage_all_time(
    config: BillingConfig = Depends(
        CoreDependencies.get_config_with_type(BillingConfig)
    ),
    db_connection: DBConnection = Depends(DatabaseDependencies.get_db_connection),
    user: models.UserBillingMixin = Depends(AuthDependencies.require_valid_user),
) -> dict[MeteredIDBase, int]:
    return await _usage_totals(config, db_connection, user)


async def _usage_totals(
    config: BillingConfig,
    db_connection: DBConnection,
    user: models.UserBillingMixin,
    *filters: bool,
) -> dict[MeteredIDBase, int]:
    usage = config.BILLING_MODELS.METERED_USAGE
    rows = await db_connection.exec(
        select((usage.metered_id, func.sum(usage.metered_usage)))
        .where(usage.user_id == user.id, *filters)
        .group_by(usage.metered_id)
    )
    return {meter: int(total) for meter, total in rows}


def get_user_metered_usage(
    config: BillingConfig = Depends(
        CoreDependencies.get_config_with_type(BillingConfig)
    ),
    cycle: dict[MeteredIDBase, int] = Depends(get_user_metered_usage_cycle),
    all_time: dict[MeteredIDBase, int] = Depends(get_user_metered_usage_all_time),
) -> dict[MeteredIDBase, int]:
    """
    Final rollup of the user's current usage, based on how we are supposed to roll up
    the given metered types.

    """
    metered_amount: dict[MeteredIDBase, int] = {}
    for metered_id, definition in config.BILLING_METERED.items():
        if definition.usage_rollup == RollupType.CURRENT_CYCLE:
            metered_amount[metered_id] = cycle.get(metered_id, 0)
        elif definition.usage_rollup == RollupType.AGGREGATE:
            metered_amount[metered_id] = all_time.get(metered_id, 0)
        else:
            raise ValueError(f"Unknown rollup type {definition.usage_rollup}")

    return metered_amount
