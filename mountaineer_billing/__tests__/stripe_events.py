import hmac
import json
import time
from collections.abc import Mapping

import httpx
from fastapi import FastAPI
from iceaxe import DBConnection
from iceaxe.mountaineer import DatabaseDependencies

from mountaineer_billing.__tests__.daemons.payloads import API_VERSION
from mountaineer_billing.webhook import router

URL = "/external/billing/webhooks/stripe"


def webhook_client(db: DBConnection) -> httpx.AsyncClient:
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[DatabaseDependencies.get_db_connection] = lambda: db
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test",
    )


def event_body(event_id: str, event_type: str, obj: Mapping[str, object]) -> bytes:
    return json.dumps(
        {
            "object": "event",
            "id": event_id,
            "type": event_type,
            "api_version": API_VERSION,
            "created": 1,
            "livemode": False,
            "pending_webhooks": 0,
            "data": {"object": obj},
        }
    ).encode()


def signature(body: bytes, secret: bytes = b"secret") -> dict[str, str]:
    timestamp = str(int(time.time()))
    digest = hmac.digest(secret, timestamp.encode() + b"." + body, "sha256").hex()
    return {"stripe-signature": f"t={timestamp},v1={digest}"}
