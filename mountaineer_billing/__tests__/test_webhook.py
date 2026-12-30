from __future__ import annotations

from collections.abc import AsyncIterator
from decimal import Decimal
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from iceaxe import DBConnection, select

from mountaineer.config import register_config_in_context

from mountaineer_billing.__tests__ import conf_models as models
from mountaineer_billing.__tests__.stripe_events import (
    URL,
    event_body,
    signature,
    webhook_client,
)
from mountaineer_billing.webhook import _json_safe_webhook_value


def test_json_safe_webhook_value_normalizes_decimal_values() -> None:
    payload = {
        "object": "invoice",
        "amount_decimal": Decimal("29.99"),
        "nested": {"fee_decimal": Decimal("1.25")},
        "line_items": [Decimal("5.00")],
    }

    assert _json_safe_webhook_value(payload) == {
        "object": "invoice",
        "amount_decimal": "29.99",
        "nested": {"fee_decimal": "1.25"},
        "line_items": ["5.00"],
    }


CUSTOMER_EVENT = event_body(
    "evt_same", "customer.updated", {"id": "cus_first", "object": "customer"}
)


@pytest_asyncio.fixture
async def client(
    config: models.AppConfig, db_connection: DBConnection
) -> AsyncIterator[httpx.AsyncClient]:
    config = config.model_copy(
        update={"STRIPE_API_KEY": "sk_test", "STRIPE_WEBHOOK_SECRET": "secret"}
    )
    with register_config_in_context(config):
        async with webhook_client(db_connection) as client:
            yield client


@pytest.fixture
def schedule(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    enqueue = AsyncMock()
    monkeypatch.setattr("mountaineer_billing.webhook.ReloadStripeObject.run", enqueue)
    return enqueue


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        b"\xff",
        b"{",
        b'{"object":"event"}',
        b'{"object":"event","id":"evt_1","type":"customer.updated","data":{}}',
        b'{"object":"event","id":"evt_1","type":"customer.updated","data":{"object":{"id":"cus_1"}}}',
        b'{"object":"event","id":"evt_1","type":"customer.updated","data":{"object":{"object":"customer"}}}',
    ],
)
async def test_invalid_webhook_returns_400_without_saving(
    client: httpx.AsyncClient,
    db_connection: DBConnection,
    body: bytes,
    schedule: AsyncMock,
) -> None:
    result = await client.post(URL, content=body, headers=signature(body))
    assert result.status_code == 400
    assert await db_connection.exec(select(models.StripeEvent)) == []
    schedule.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", [True, False], ids=["missing", "wrong_secret"])
async def test_unsigned_event_cannot_schedule_or_write(
    client: httpx.AsyncClient,
    db_connection: DBConnection,
    schedule: AsyncMock,
    missing: bool,
) -> None:
    headers = {} if missing else signature(CUSTOMER_EVENT, b"wrong")
    response = await client.post(URL, content=CUSTOMER_EVENT, headers=headers)
    assert response.status_code == 400
    assert await db_connection.exec(select(models.StripeEvent)) == []
    schedule.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_webhook_write_does_not_enqueue(
    client: httpx.AsyncClient,
    db_connection: DBConnection,
    schedule: AsyncMock,
) -> None:
    body = CUSTOMER_EVENT
    async with db_connection.transaction():
        await db_connection.conn.execute("SET TRANSACTION READ ONLY")
        response = await client.post(URL, content=body, headers=signature(body))
        assert response.status_code == 500
    assert await db_connection.exec(select(models.StripeEvent)) == []
    schedule.assert_not_awaited()


@pytest.mark.asyncio
async def test_webhook_retry_schedules_original_event_and_rejects_conflicts(
    client: httpx.AsyncClient,
    db_connection: DBConnection,
    schedule: AsyncMock,
) -> None:
    body = CUSTOMER_EVENT
    schedule.side_effect = [RuntimeError("worker unavailable"), None]
    for status in (500, 200):
        response = await client.post(URL, content=body, headers=signature(body))
        assert response.status_code == status
    [original] = await db_connection.exec(select(models.StripeEvent))
    assert [call.kwargs["event_id"] for call in schedule.await_args_list] == [
        original.id,
        original.id,
    ]
    conflict = body.replace(b"cus_first", b"cus_changed")
    result = await client.post(URL, content=conflict, headers=signature(conflict))
    assert result.status_code == 409
    assert schedule.await_count == 2
    [saved] = await db_connection.exec(select(models.StripeEvent))
    assert saved.payload == original.payload and saved.stripe_object_id == "cus_first"
