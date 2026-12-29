from datetime import UTC, date, datetime
from uuid import UUID, uuid4

from iceaxe import DBConnection

from mountaineer_billing import models
from mountaineer_billing.config import BillingConfig
from mountaineer_billing.exceptions import UsageAlreadyRecorded
from mountaineer_billing.products import MeteredIDBase


async def lock_meter(
    db: DBConnection, user: models.UserBillingMixin, meter: MeteredIDBase
) -> None:
    """Serialize the balance read and debit in the caller's transaction."""
    await db.conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
        f"prepaid:{user.id}:{meter}",
    )


async def claim_usage(
    config: BillingConfig,
    db: DBConnection,
    user: models.UserBillingMixin,
    meter: MeteredIDBase,
    operation_id: UUID,
) -> None:
    """Claim once inside the debit transaction. A rollback releases the claim."""
    table = config.BILLING_MODELS.USAGE_OPERATION
    if table is None:
        raise ValueError("Configure USAGE_OPERATION before passing operation_id")
    inserted = await db.upsert(
        [table(user_id=user.id, metered_id=meter, operation_id=operation_id)],
        conflict_fields=(table.user_id, table.metered_id, table.operation_id),
        returning_fields=(table.id,),
    )
    if not inserted:
        raise UsageAlreadyRecorded(operation_id)


async def metered_atomic_increase(
    *,
    user: models.UserBillingMixin,
    metered_id: MeteredIDBase,
    metered_date: date,
    value: int,
    is_perpetual: bool,
    db_connection: DBConnection,
    config: BillingConfig,
) -> int:
    table = config.BILLING_MODELS.METERED_USAGE.get_table_name()
    now = datetime.now(UTC)
    updated_metered_usage = await db_connection.conn.fetchval(
        f"""
        INSERT INTO "{table}"
        (id, metered_id, metered_date, is_perpetual, user_id, metered_usage, synced_usage, created_at, updated_at)
        VALUES
        ($1, $2, $3, $4, $5, $6, $7, $8, $8)
        ON CONFLICT (metered_id, metered_date, is_perpetual, user_id)
        DO UPDATE SET metered_usage = "{table}"."metered_usage" + $6
        RETURNING metered_usage
        """,
        uuid4(),
        metered_id,
        metered_date,
        is_perpetual,
        user.id,
        value,
        0,
        now,
    )

    return int(updated_metered_usage)
