from collections.abc import Mapping
from decimal import Decimal

import stripe
from fastapi import APIRouter, Depends, HTTPException, Request
from iceaxe import DBConnection
from iceaxe.mountaineer import DatabaseDependencies
from stripe import SignatureVerificationError

from mountaineer import CoreDependencies

from mountaineer_billing.config import BillingConfig
from mountaineer_billing.daemons import ReloadStripeObject
from mountaineer_billing.daemons.reload_stripe_object import (
    extract_customer_id,
    nested_id,
    stripe_object_to_dict,
    to_datetime,
)
from mountaineer_billing.logging import LOGGER
from mountaineer_billing.prepaid import handle_refill_event

router = APIRouter(prefix="/external/billing")


def _json_safe_webhook_value(value: object) -> object:
    """Preserve the precise text of Stripe decimals when saving nested JSON."""
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, Mapping):
        return {
            str(key): _json_safe_webhook_value(nested_value)
            for key, nested_value in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_json_safe_webhook_value(item) for item in value]
    return value


@router.post("/webhooks/stripe")
async def stripe_webhook(
    request: Request,
    config: BillingConfig = Depends(
        CoreDependencies.get_config_with_type(BillingConfig)
    ),
    db_connection: DBConnection = Depends(DatabaseDependencies.get_db_connection),
) -> dict[str, str | bool]:
    if not config.STRIPE_WEBHOOK_SECRET or not config.STRIPE_API_KEY:
        raise HTTPException(503, "Stripe billing is not configured")
    payload = await request.body()
    signature_header = request.headers.get("stripe-signature", "")

    try:
        event = stripe.Webhook.construct_event(
            payload,
            signature_header,
            config.STRIPE_WEBHOOK_SECRET,
            api_key=config.STRIPE_API_KEY,
        )
    except SignatureVerificationError:
        LOGGER.error("Invalid Stripe webhook signature")
        raise

    event_payload = stripe_object_to_dict(event)
    stripe_event_id = event_payload.get("id")
    stripe_event_type = event_payload.get("type")
    if not isinstance(stripe_event_id, str) or not isinstance(stripe_event_type, str):
        raise ValueError("Stripe event payload is missing required id or type fields")

    data = event_payload.get("data")
    data_object = data.get("object") if isinstance(data, dict) else None
    raw_object = data_object if isinstance(data_object, dict) else {}
    object_type = raw_object.get("object")

    stripe_event = config.BILLING_MODELS.STRIPE_EVENT(
        stripe_event_id=stripe_event_id,
        stripe_event_type=stripe_event_type,
        stripe_object_id=nested_id(raw_object),
        stripe_object_type=object_type if isinstance(object_type, str) else None,
        stripe_customer_id=extract_customer_id(raw_object),
        livemode=bool(event_payload.get("livemode", False)),
        stripe_created_at=to_datetime(event_payload.get("created")),
        payload={
            key: _json_safe_webhook_value(value) for key, value in event_payload.items()
        },
    )
    upsert_results = await db_connection.upsert(
        [stripe_event],
        conflict_fields=(config.BILLING_MODELS.STRIPE_EVENT.stripe_event_id,),
        update_fields=(
            config.BILLING_MODELS.STRIPE_EVENT.stripe_event_type,
            config.BILLING_MODELS.STRIPE_EVENT.stripe_object_id,
            config.BILLING_MODELS.STRIPE_EVENT.stripe_object_type,
            config.BILLING_MODELS.STRIPE_EVENT.stripe_customer_id,
            config.BILLING_MODELS.STRIPE_EVENT.livemode,
            config.BILLING_MODELS.STRIPE_EVENT.stripe_created_at,
            config.BILLING_MODELS.STRIPE_EVENT.payload,
        ),
        returning_fields=(config.BILLING_MODELS.STRIPE_EVENT.id,),
    )
    if not upsert_results:
        raise ValueError("Failed to persist validated Stripe event")

    saved_event_id = upsert_results[0][0]
    await handle_refill_event(event, config, db_connection)
    await ReloadStripeObject().run(event_id=saved_event_id)

    return dict(success=True, event_id=stripe_event_id)
