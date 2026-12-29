from collections.abc import Mapping
from decimal import Decimal

import stripe
from fastapi import APIRouter, Depends, HTTPException, Request
from iceaxe import DBConnection, select
from iceaxe.mountaineer import DatabaseDependencies
from stripe import SignatureVerificationError

from mountaineer import CoreDependencies

from mountaineer_billing.config import BillingConfig
from mountaineer_billing.daemons import ReloadStripeObject
from mountaineer_billing.daemons.reload_stripe_object import (
    OBJECT_TYPE_TO_ADAPTER,
    extract_customer_id,
    nested_id,
    should_skip_typed_object_hydration,
    stripe_object_to_dict,
    to_datetime,
)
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
    if not config.stripe_configured:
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
    except SignatureVerificationError as exc:
        raise HTTPException(400, "Invalid Stripe webhook signature") from exc
    except (ValueError, AttributeError, TypeError) as exc:
        raise HTTPException(400, "Invalid Stripe event payload") from exc

    event_payload = stripe_object_to_dict(event)
    stripe_event_id = event_payload.get("id")
    stripe_event_type = event_payload.get("type")
    if not (
        isinstance(stripe_event_id, str)
        and stripe_event_id
        and isinstance(stripe_event_type, str)
        and stripe_event_type
    ):
        raise HTTPException(
            400, "Stripe event payload is missing required id or type fields"
        )

    data = event_payload.get("data")
    raw_object = data.get("object") if isinstance(data, dict) else None
    if not isinstance(raw_object, dict):
        raise HTTPException(400, "Invalid Stripe event data")
    object_type = raw_object.get("object")
    if not isinstance(object_type, str) or not object_type:
        raise HTTPException(400, "Missing Stripe object type")
    object_id = nested_id(raw_object)
    if (
        object_type in OBJECT_TYPE_TO_ADAPTER
        and not object_id
        and not should_skip_typed_object_hydration(
            event_type=stripe_event_type,
            object_type=object_type,
            stripe_object_payload=raw_object,
        )
    ):
        raise HTTPException(400, "Missing Stripe object id")

    stripe_event = config.BILLING_MODELS.STRIPE_EVENT(
        stripe_event_id=stripe_event_id,
        stripe_event_type=stripe_event_type,
        stripe_object_id=object_id,
        stripe_object_type=object_type,
        stripe_customer_id=extract_customer_id(raw_object),
        livemode=bool(event_payload.get("livemode", False)),
        stripe_created_at=to_datetime(event_payload.get("created")),
        payload={
            key: _json_safe_webhook_value(value) for key, value in event_payload.items()
        },
    )
    table = config.BILLING_MODELS.STRIPE_EVENT
    inserted = await db_connection.upsert(
        [stripe_event],
        conflict_fields=(table.stripe_event_id,),
        returning_fields=(table.id,),
    )
    if inserted:
        saved_event_id = inserted[0][0]
    else:
        # A previous delivery may have committed the event but failed to queue it.
        [saved] = await db_connection.exec(
            select(table).where(table.stripe_event_id == stripe_event_id)
        )
        if saved.payload != stripe_event.payload:
            raise HTTPException(409, "Conflicting Stripe event payload")
        saved_event_id = saved.id
    await handle_refill_event(event, config, db_connection)
    await ReloadStripeObject().run(event_id=saved_event_id)

    return dict(success=True, event_id=stripe_event_id)
