from datetime import date

import pytest
from iceaxe import DBConnection, select

from mountaineer_billing.__tests__ import conf_models as models
from mountaineer_billing.metered import metered_atomic_increase


@pytest.mark.parametrize(
    "current_value, increment, expected", [(None, 200, 200), (100, 17, 117)]
)
@pytest.mark.asyncio
async def test_metered_atomic_increment(
    current_value: int | None,
    increment: int,
    expected: int,
    db_connection: DBConnection,
    user: models.User,
    config: models.AppConfig,
) -> None:
    metered_id = models.MeteredID.ITEM_GENERATION
    metered_date = date(2026, 1, 3)
    if current_value is not None:
        metered_record = models.MeteredUsage(
            metered_id=metered_id,
            metered_date=metered_date,
            user_id=user.id,
            metered_usage=current_value,
        )
        await db_connection.insert([metered_record])

    result = await metered_atomic_increase(
        user=user,
        value=increment,
        metered_id=metered_id,
        metered_date=metered_date,
        is_perpetual=False,
        db_connection=db_connection,
        config=config,
    )
    [stored] = await db_connection.exec(select(models.MeteredUsage))
    assert result == stored.metered_usage == expected
    assert (stored.user_id, stored.metered_id, stored.metered_date) == (
        user.id,
        metered_id,
        metered_date,
    )
