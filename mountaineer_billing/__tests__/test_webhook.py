from __future__ import annotations

import hmac
import json
import time
from collections.abc import AsyncIterator
from decimal import Decimal
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from iceaxe import DBConnection, select
from iceaxe.mountaineer import DatabaseDependencies

from mountaineer.config import register_config_in_context

from mountaineer_billing.__tests__ import conf_models as models
from mountaineer_billing.__tests__.daemons.payloads import API_VERSION
from mountaineer_billing.webhook import _json_safe_webhook_value, router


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


URL = "/external/billing/webhooks/stripe"


@pytest_asyncio.fixture
async def client(
    config: models.AppConfig, db_connection: DBConnection
) -> AsyncIterator[httpx.AsyncClient]:
    config = config.model_copy(
        update={"STRIPE_API_KEY": "sk_test", "STRIPE_WEBHOOK_SECRET": "secret"}
    )
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[DatabaseDependencies.get_db_connection] = lambda: (
        db_connection
    )
    with register_config_in_context(config):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
        ) as client:
            yield client


def signature(body: bytes) -> dict[str, str]:
    timestamp = str(int(time.time()))
    digest = hmac.digest(b"secret", timestamp.encode() + b"." + body, "sha256").hex()
    return {"stripe-signature": f"t={timestamp},v1={digest}"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        b"",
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
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    schedule = AsyncMock()
    monkeypatch.setattr("mountaineer_billing.webhook.ReloadStripeObject.run", schedule)
    result = await client.post(
        URL, content=body, headers=signature(body) if body else {}
    )
    assert result.status_code == 400
    assert await db_connection.exec(select(models.StripeEvent)) == []
    schedule.assert_not_awaited()


@pytest.mark.asyncio
async def test_webhook_retry_schedules_original_event_and_rejects_conflicts(
    client: httpx.AsyncClient,
    db_connection: DBConnection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    schedule = AsyncMock(side_effect=[RuntimeError("worker unavailable"), None, None])
    monkeypatch.setattr("mountaineer_billing.webhook.ReloadStripeObject.run", schedule)
    body = json.dumps(
        {
            "object": "event",
            "id": "evt_same",
            "type": "customer.updated",
            "api_version": API_VERSION,
            "created": 1,
            "livemode": False,
            "pending_webhooks": 0,
            "data": {"object": {"id": "cus_first", "object": "customer"}},
        }
    ).encode()
    async with db_connection.transaction():
        await db_connection.conn.execute("SET TRANSACTION READ ONLY")
        response = await client.post(URL, content=body, headers=signature(body))
        assert response.status_code == 500
    assert await db_connection.exec(select(models.StripeEvent)) == []
    schedule.assert_not_awaited()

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
