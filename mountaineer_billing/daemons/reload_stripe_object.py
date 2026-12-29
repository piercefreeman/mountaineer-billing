from __future__ import annotations

import warnings
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID

import stripe
from iceaxe import DBConnection, select
from iceaxe.mountaineer import DatabaseDependencies
from pydantic import BaseModel
from waymark import Depend, RetryPolicy, Workflow, action, workflow

from mountaineer.dependencies import CoreDependencies

from mountaineer_billing.config import BillingConfig
from mountaineer_billing.dependencies.stripe import (
    INTERNAL_USER_ID_KEY,
    PREPAID_TERMS_KEY,
)
from mountaineer_billing.enums import SyncStatus
from mountaineer_billing.models import PrepaidTerms
from mountaineer_billing.stripe.types import (
    VERSION_DISCRIMINATOR_FIELD,
    StripeChargeAdapter,
    StripeChargePayload,
    StripeCheckoutSessionAdapter,
    StripeCheckoutSessionPayload,
    StripeCustomerAdapter,
    StripeCustomerPayload,
    StripeEventPayload,
    StripeInvoiceAdapter,
    StripeInvoicePayload,
    StripePaymentIntentAdapter,
    StripePaymentIntentPayload,
    StripePriceAdapter,
    StripePricePayload,
    StripeProductAdapter,
    StripeProductPayload,
    StripeSubscriptionAdapter,
    StripeSubscriptionPayload,
)

OBJECT_TYPE_TO_FIELD = {
    "charge": "charge",
    "checkout.session": "checkout_session",
    "customer": "customer",
    "invoice": "invoice",
    "payment_intent": "payment_intent",
    "price": "price",
    "product": "product",
    "subscription": "subscription",
}

OBJECT_TYPE_TO_ADAPTER = {
    "charge": StripeChargeAdapter,
    "checkout.session": StripeCheckoutSessionAdapter,
    "customer": StripeCustomerAdapter,
    "invoice": StripeInvoiceAdapter,
    "payment_intent": StripePaymentIntentAdapter,
    "price": StripePriceAdapter,
    "product": StripeProductAdapter,
    "subscription": StripeSubscriptionAdapter,
}

STRIPE_OBJECT_UPDATE_FIELD_NAMES = (
    "object_type",
    "api_version",
    "generic_payload",
    "charge",
    "checkout_session",
    "customer",
    "invoice",
    "payment_intent",
    "price",
    "product",
    "subscription",
    "stripe_customer_id",
    "internal_user_id",
    "sync_status",
    "dirty_since",
    "latest_event_created_at",
    "last_reconciled_at",
    "next_reconcile_at",
    "locked_at",
    "retry_count",
    "last_error",
    "remote_created_at",
    "remote_deleted_at",
    "updated_at",
)


def get_billing_config() -> BillingConfig:
    return CoreDependencies.get_config_with_type(BillingConfig)()


def utcnow() -> datetime:
    return datetime.now(UTC)


def to_datetime(value: object) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, UTC)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)
    return None


def stripe_object_to_dict(stripe_object: Any) -> dict[str, Any]:
    if isinstance(stripe_object, dict):
        return stripe_object

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        if hasattr(stripe_object, "to_dict"):
            return stripe_object.to_dict(recursive=True)
        if hasattr(stripe_object, "to_dict_recursive"):
            return stripe_object.to_dict_recursive()

    raise ValueError(f"Cannot serialize stripe object: {stripe_object!r}")


def nested_id(value: object) -> str | None:
    """Resolve raw Stripe IDs, generated root wrappers and expanded objects."""
    match value:
        case str():
            return value
        case {"id": str(raw_id)} | object(root=str(raw_id)) | object(id=str(raw_id)):
            return raw_id
    return None


def get_metadata(payload: dict[str, Any]) -> dict[str, str]:
    metadata = payload.get("metadata")
    if isinstance(metadata, dict):
        return {str(key): str(value) for key, value in metadata.items()}
    return {}


def extract_customer_id(payload: dict[str, Any]) -> str | None:
    object_type = payload.get("object")
    if object_type == "customer":
        customer_id = payload.get("id")
        return customer_id if isinstance(customer_id, str) else None

    return nested_id(payload.get("customer"))


def extract_internal_user_id(payload: dict[str, Any]) -> UUID | None:
    metadata_value = get_metadata(payload).get(INTERNAL_USER_ID_KEY)
    if metadata_value:
        try:
            return UUID(metadata_value)
        except ValueError:
            return None

    if payload.get("object") == "checkout.session":
        client_reference_id = payload.get("client_reference_id")
        if isinstance(client_reference_id, str):
            try:
                return UUID(client_reference_id)
            except ValueError:
                return None

    customer = payload.get("customer")
    if isinstance(customer, dict):
        return extract_internal_user_id(customer)

    return None


def should_skip_typed_object_hydration(
    *,
    event_type: str | None,
    object_type: object,
    stripe_object_payload: dict[str, Any],
) -> bool:
    """
    Allow preview invoices without ids to stay in the audit log.

    Stripe can emit ``invoice.upcoming`` previews without a canonical invoice id.
    Those payloads should still be loadable from ``StripeEvent``, but they cannot
    be re-hydrated into the generated ``InvoiceModel`` for newer API versions.
    """

    return (
        object_type == "invoice"
        and event_type == "invoice.upcoming"
        and not isinstance(stripe_object_payload.get("id"), str)
    )


class ReloadStripeObjectPayload(BaseModel):
    event: StripeEventPayload
    charge: StripeChargePayload = None
    checkout_session: StripeCheckoutSessionPayload = None
    customer: StripeCustomerPayload = None
    invoice: StripeInvoicePayload = None
    payment_intent: StripePaymentIntentPayload = None
    price: StripePricePayload = None
    product: StripeProductPayload = None
    subscription: StripeSubscriptionPayload = None


class ReloadStripeObjectRequest(BaseModel):
    event_id: UUID


class LoadSavedStripeEventResponse(BaseModel):
    event_id: UUID
    stripe_event_id: str
    livemode: bool
    latest_event_created_at: datetime | None = None
    payload: ReloadStripeObjectPayload


class ReloadStripeObjectResponse(BaseModel):
    event_id: UUID
    stripe_event_id: str
    stripe_object_id: str
    object_type: str
    stripe_customer_id: str | None = None


class PersistedStripeObjectResponse(BaseModel):
    stripe_object_id: str
    object_type: str
    stripe_customer_id: str | None = None


@workflow
class ReloadStripeObject(Workflow):
    """
    Replay one saved Stripe event into the raw Stripe-object mirror.

    This workflow intentionally starts from the local ``StripeEvent`` primary key
    instead of accepting a raw webhook payload. The saved event row is the
    canonical audit record for the webhook we already validated, which makes the
    workflow suitable for normal webhook processing, targeted replays, and manual
    backfills without having to re-thread request-time state through the system.

    The workflow is split into three stages:

    1. ``load_saved_stripe_event`` fetches the stored event row, reconstructs it as
       a real ``stripe.Event`` via ``stripe.Event.construct_from(...)``, and then
       re-hydrates the event's ``data.object`` into a typed payload container with
       one optional field per supported Stripe object family.
    2. The workflow body performs an explicit if/then dispatch based on whichever
       typed field is populated. Each branch calls a dedicated action for that
       object family, while the actual database upsert path is shared.
    3. ``materialize_updated_customer_subscriptions`` uses the refreshed raw mirror
       row to trigger a customer-scoped rebuild of the derived billing
       projections whenever the updated Stripe object can be tied back to a
       Stripe customer.

    This shape is deliberate:

    - the Stripe SDK reserialization is isolated to one action;
    - the workflow control flow stays explicit and easy to extend;
    - each supported object type has a narrow action boundary for future
      object-specific logic;
    - the shared upsert helper keeps the raw ``StripeObject`` mirror write path
      consistent across all object families; and
    - projection rebuilds stay downstream of raw mirror writes so the
      materialized tables always derive from the newly persisted source of truth.
    """

    async def run(  # type: ignore[override]
        self,
        *,
        event_id: UUID,
    ) -> ReloadStripeObjectResponse:
        hydrated_event = await self.run_action(
            load_saved_stripe_event(ReloadStripeObjectRequest(event_id=event_id)),
            retry=RetryPolicy(attempts=3, backoff_seconds=5),
            timeout=timedelta(seconds=30),
        )

        if hydrated_event.payload.charge is not None:
            reloaded_object = await self.run_action(
                reload_charge(hydrated_event),
                retry=RetryPolicy(attempts=3, backoff_seconds=5),
                timeout=timedelta(seconds=30),
            )
        elif hydrated_event.payload.checkout_session is not None:
            reloaded_object = await self.run_action(
                reload_checkout_session(hydrated_event),
                retry=RetryPolicy(attempts=3, backoff_seconds=5),
                timeout=timedelta(seconds=30),
            )
        elif hydrated_event.payload.customer is not None:
            reloaded_object = await self.run_action(
                reload_customer(hydrated_event),
                retry=RetryPolicy(attempts=3, backoff_seconds=5),
                timeout=timedelta(seconds=30),
            )
        elif hydrated_event.payload.invoice is not None:
            # `invoice.upcoming` carries a preview invoice, not a canonical invoice
            # snapshot. Those payloads can omit `id`, so keep the webhook in the
            # StripeEvent audit log but do not mirror it into StripeObject.
            if hydrated_event.payload.event.type == "invoice.upcoming":
                reloaded_object = await self.run_action(
                    ignore_unsupported_stripe_payload(hydrated_event),
                    retry=RetryPolicy(attempts=3, backoff_seconds=5),
                    timeout=timedelta(seconds=30),
                )
            else:
                reloaded_object = await self.run_action(
                    reload_invoice(hydrated_event),
                    retry=RetryPolicy(attempts=3, backoff_seconds=5),
                    timeout=timedelta(seconds=30),
                )
        elif hydrated_event.payload.payment_intent is not None:
            reloaded_object = await self.run_action(
                reload_payment_intent(hydrated_event),
                retry=RetryPolicy(attempts=3, backoff_seconds=5),
                timeout=timedelta(seconds=30),
            )
        elif hydrated_event.payload.price is not None:
            reloaded_object = await self.run_action(
                reload_price(hydrated_event),
                retry=RetryPolicy(attempts=3, backoff_seconds=5),
                timeout=timedelta(seconds=30),
            )
        elif hydrated_event.payload.product is not None:
            reloaded_object = await self.run_action(
                reload_product(hydrated_event),
                retry=RetryPolicy(attempts=3, backoff_seconds=5),
                timeout=timedelta(seconds=30),
            )
        elif hydrated_event.payload.subscription is not None:
            reloaded_object = await self.run_action(
                reload_subscription(hydrated_event),
                retry=RetryPolicy(attempts=3, backoff_seconds=5),
                timeout=timedelta(seconds=30),
            )
        else:
            reloaded_object = await self.run_action(
                ignore_unsupported_stripe_payload(hydrated_event),
                retry=RetryPolicy(attempts=1),
                timeout=timedelta(seconds=5),
            )

        return await self.run_action(
            materialize_updated_customer_subscriptions(reloaded_object),
            retry=RetryPolicy(attempts=3, backoff_seconds=5),
            timeout=timedelta(seconds=60),
        )


@action
async def load_saved_stripe_event(
    request: ReloadStripeObjectRequest,
    config: BillingConfig = Depend(get_billing_config),  # type: ignore[assignment]
    db_connection: DBConnection = Depend(DatabaseDependencies.get_db_connection),  # type: ignore[assignment]
) -> LoadSavedStripeEventResponse:
    """Load a saved event row and fan it back out into typed Stripe payloads."""

    event_query = select(config.BILLING_MODELS.STRIPE_EVENT).where(
        config.BILLING_MODELS.STRIPE_EVENT.id == request.event_id
    )
    saved_events = await db_connection.exec(event_query)
    if not saved_events:
        raise ValueError(f"Stripe event {request.event_id} was not found")

    saved_event = saved_events[0]
    stripe_event = stripe.Event.construct_from(
        saved_event.payload, config.STRIPE_API_KEY
    )
    stripe_object = stripe_event.data.object
    stripe_object_payload = stripe_object_to_dict(stripe_object)
    object_type = stripe_object_payload.get("object")
    api_version = saved_event.payload.get("api_version")
    event_type = saved_event.payload.get("type")

    payload_kwargs: dict[str, Any] = {
        "event": saved_event.typed_payload,
    }

    if object_type in OBJECT_TYPE_TO_ADAPTER and not should_skip_typed_object_hydration(
        event_type=event_type,
        object_type=object_type,
        stripe_object_payload=stripe_object_payload,
    ):
        adapter = OBJECT_TYPE_TO_ADAPTER[object_type]
        field_name = OBJECT_TYPE_TO_FIELD[object_type]
        payload_kwargs[field_name] = adapter.validate_python(
            stripe_object_payload,
            api_version=api_version,
        )

    return LoadSavedStripeEventResponse(
        event_id=saved_event.id,
        stripe_event_id=saved_event.stripe_event_id,
        livemode=saved_event.livemode,
        latest_event_created_at=saved_event.stripe_created_at,
        payload=ReloadStripeObjectPayload(**payload_kwargs),
    )


@action
async def reload_charge(
    request: LoadSavedStripeEventResponse,
    config: BillingConfig = Depend(get_billing_config),  # type: ignore[assignment]
    db_connection: DBConnection = Depend(DatabaseDependencies.get_db_connection),  # type: ignore[assignment]
) -> ReloadStripeObjectResponse:
    """Upsert the charge snapshot referenced by the saved event."""

    if request.payload.charge is None:
        raise ValueError("Charge payload is required")
    return await _reload_stripe_object(
        request=request,
        object_type="charge",
        object_payload=request.payload.charge,
        config=config,
        db_connection=db_connection,
    )


@action
async def reload_checkout_session(
    request: LoadSavedStripeEventResponse,
    config: BillingConfig = Depend(get_billing_config),  # type: ignore[assignment]
    db_connection: DBConnection = Depend(DatabaseDependencies.get_db_connection),  # type: ignore[assignment]
) -> ReloadStripeObjectResponse:
    """Upsert the checkout-session snapshot referenced by the saved event."""

    if request.payload.checkout_session is None:
        raise ValueError("Checkout session payload is required")
    return await _reload_stripe_object(
        request=request,
        object_type="checkout.session",
        object_payload=request.payload.checkout_session,
        config=config,
        db_connection=db_connection,
    )


@action
async def reload_customer(
    request: LoadSavedStripeEventResponse,
    config: BillingConfig = Depend(get_billing_config),  # type: ignore[assignment]
    db_connection: DBConnection = Depend(DatabaseDependencies.get_db_connection),  # type: ignore[assignment]
) -> ReloadStripeObjectResponse:
    """Upsert the customer snapshot referenced by the saved event."""

    if request.payload.customer is None:
        raise ValueError("Customer payload is required")
    return await _reload_stripe_object(
        request=request,
        object_type="customer",
        object_payload=request.payload.customer,
        config=config,
        db_connection=db_connection,
    )


@action
async def reload_invoice(
    request: LoadSavedStripeEventResponse,
    config: BillingConfig = Depend(get_billing_config),  # type: ignore[assignment]
    db_connection: DBConnection = Depend(DatabaseDependencies.get_db_connection),  # type: ignore[assignment]
) -> ReloadStripeObjectResponse:
    """Upsert the invoice snapshot referenced by the saved event."""

    if request.payload.invoice is None:
        raise ValueError("Invoice payload is required")
    return await _reload_stripe_object(
        request=request,
        object_type="invoice",
        object_payload=request.payload.invoice,
        config=config,
        db_connection=db_connection,
    )


@action
async def reload_payment_intent(
    request: LoadSavedStripeEventResponse,
    config: BillingConfig = Depend(get_billing_config),  # type: ignore[assignment]
    db_connection: DBConnection = Depend(DatabaseDependencies.get_db_connection),  # type: ignore[assignment]
) -> ReloadStripeObjectResponse:
    """Upsert the payment-intent snapshot referenced by the saved event."""

    if request.payload.payment_intent is None:
        raise ValueError("Payment intent payload is required")
    return await _reload_stripe_object(
        request=request,
        object_type="payment_intent",
        object_payload=request.payload.payment_intent,
        config=config,
        db_connection=db_connection,
    )


@action
async def reload_price(
    request: LoadSavedStripeEventResponse,
    config: BillingConfig = Depend(get_billing_config),  # type: ignore[assignment]
    db_connection: DBConnection = Depend(DatabaseDependencies.get_db_connection),  # type: ignore[assignment]
) -> ReloadStripeObjectResponse:
    """Upsert the price snapshot referenced by the saved event."""

    if request.payload.price is None:
        raise ValueError("Price payload is required")
    return await _reload_stripe_object(
        request=request,
        object_type="price",
        object_payload=request.payload.price,
        config=config,
        db_connection=db_connection,
    )


@action
async def reload_product(
    request: LoadSavedStripeEventResponse,
    config: BillingConfig = Depend(get_billing_config),  # type: ignore[assignment]
    db_connection: DBConnection = Depend(DatabaseDependencies.get_db_connection),  # type: ignore[assignment]
) -> ReloadStripeObjectResponse:
    """Upsert the product snapshot referenced by the saved event."""

    if request.payload.product is None:
        raise ValueError("Product payload is required")
    return await _reload_stripe_object(
        request=request,
        object_type="product",
        object_payload=request.payload.product,
        config=config,
        db_connection=db_connection,
    )


@action
async def reload_subscription(
    request: LoadSavedStripeEventResponse,
    config: BillingConfig = Depend(get_billing_config),  # type: ignore[assignment]
    db_connection: DBConnection = Depend(DatabaseDependencies.get_db_connection),  # type: ignore[assignment]
) -> ReloadStripeObjectResponse:
    """Upsert the subscription snapshot referenced by the saved event."""

    if request.payload.subscription is None:
        raise ValueError("Subscription payload is required")
    return await _reload_stripe_object(
        request=request,
        object_type="subscription",
        object_payload=request.payload.subscription,
        config=config,
        db_connection=db_connection,
    )


@action
async def ignore_unsupported_stripe_payload(
    request: LoadSavedStripeEventResponse,
) -> ReloadStripeObjectResponse:
    """Acknowledge saved webhook events whose object types we do not mirror."""

    return ReloadStripeObjectResponse(
        event_id=request.event_id,
        stripe_event_id=request.stripe_event_id,
        stripe_object_id=request.stripe_event_id,
        object_type="unsupported",
        stripe_customer_id=None,
    )


@action
async def materialize_updated_customer_subscriptions(
    request: ReloadStripeObjectResponse,
) -> ReloadStripeObjectResponse:
    """Rebuild derived subscription state after a raw Stripe object refresh."""

    if request.stripe_customer_id is None:
        return request

    from .materialize_subscriptions import MaterializeSubscriptions

    await MaterializeSubscriptions().run(stripe_customer_id=request.stripe_customer_id)
    return request


async def _reload_stripe_object(
    *,
    request: LoadSavedStripeEventResponse,
    object_type: str,
    object_payload: BaseModel,
    config: BillingConfig,
    db_connection: DBConnection,
) -> ReloadStripeObjectResponse:
    persisted_object = await upsert_stripe_object_snapshot(
        object_type=object_type,
        object_payload=object_payload,
        livemode=request.livemode,
        latest_event_created_at=request.latest_event_created_at,
        config=config,
        db_connection=db_connection,
    )

    return ReloadStripeObjectResponse(
        event_id=request.event_id,
        stripe_event_id=request.stripe_event_id,
        stripe_object_id=persisted_object.stripe_object_id,
        object_type=persisted_object.object_type,
        stripe_customer_id=persisted_object.stripe_customer_id,
    )


def stripe_object_update_fields(
    config: BillingConfig,
    *,
    include_latest_event_created_at: bool = True,
) -> tuple[Any, ...]:
    field_names = STRIPE_OBJECT_UPDATE_FIELD_NAMES
    if not include_latest_event_created_at:
        field_names = tuple(
            field_name
            for field_name in STRIPE_OBJECT_UPDATE_FIELD_NAMES
            if field_name != "latest_event_created_at"
        )

    return tuple(
        getattr(config.BILLING_MODELS.STRIPE_OBJECT, field_name)
        for field_name in field_names
    )


def validate_prepaid_checkout(
    session: StripeCheckoutSessionPayload,
    terms: PrepaidTerms,
    *,
    user_id: UUID | None,
    stripe_customer_id: str | None,
) -> PrepaidTerms | None:
    """Return the original pack terms only when the session proves payment.

    The webhook and bulk sync call this before writing a StripeObject. A
    later rebuild calls it again with the local account about to receive
    the credits. A valid Stripe signature alone cannot tell us whether the
    worker selected the right user or the right pack.

    1. Require a payment session. A completed card setup also produces a
       Checkout event, but the customer has only authorized future charges.
    2. Match the offer to both the caller's account and the session's
       client reference and Stripe customer. On import, the user ID from
       metadata can disagree with the client reference. On replay, the
       local customer link may have changed since the original purchase.
    3. Return None for an unpaid session. A delayed payment can complete
       Checkout before funds arrive. Keep the offer so a later payment
       event can be checked against the same terms.
    4. Require a completed session with a PaymentIntent and no subscription.
       Subscription payments are credited from invoices, so processing
       them here could grant access twice. Match the total and currency
       to the offer before inspecting the individual items.
    5. Inspect the entire item list. Two cheaper items could add up to the
       expected total. Require exactly one unit of the agreed Stripe price
       and verify its unit price, subtotal, final amount and currency.

    A mismatch raises ValueError before the caller replaces the stored
    session or grants credits. Falling back to today's catalog could change
    the number of units a customer bought.
    """
    if session is None or session.mode != "payment":
        raise ValueError("Expected a prepaid payment session")
    if not terms.matches_account(user_id, stripe_customer_id):
        raise ValueError(f"Prepaid checkout account mismatch for {session.id}")
    customer = nested_id(session.customer)
    if not terms.matches_account(session.client_reference_id, customer):
        raise ValueError(f"Prepaid checkout customer mismatch for {session.id}")

    if session.payment_status != "paid":
        return None
    if (
        session.status != "complete"
        or not nested_id(session.payment_intent)
        or session.subscription
    ):
        raise ValueError("Expected a completed one-time prepaid payment")
    if not terms.matches_amount(session.amount_total, session.currency):
        raise ValueError("Prepaid checkout payment mismatch")

    items = session.line_items
    if not items or items.has_more or len(items.data) != 1:
        raise ValueError("Expected one prepaid pack")
    item = items.data[0]
    if item.quantity != 1 or not item.price or item.price.id != terms.stripe_price_id:
        raise ValueError("Prepaid pack mismatch")
    if not terms.matches_amount(item.price.unit_amount, item.price.currency):
        raise ValueError("Prepaid pack price mismatch")
    if item.amount_subtotal != item.amount_total or not terms.matches_amount(
        item.amount_total, item.currency
    ):
        raise ValueError("Prepaid pack total mismatch")
    return terms


def needs_checkout_line_items(session: StripeCheckoutSessionPayload) -> bool:
    """Decide whether to fetch all pages before verifying a one-time payment.

    Webhooks can omit the items and bulk sync can include only the first
    page. Even a single visible pack can hide more items when has_more is
    true. An empty list on a paid session also needs a fresh lookup.
    """
    if not session or session.mode != "payment" or session.payment_status != "paid":
        return False
    items = session.line_items
    return not items or not items.data or items.has_more


async def upsert_stripe_object_snapshot(
    *,
    object_type: str,
    object_payload: BaseModel,
    livemode: bool,
    latest_event_created_at: datetime | None,
    config: BillingConfig,
    db_connection: DBConnection,
    include_latest_event_created_at: bool = True,
    synced_at: datetime | None = None,
) -> PersistedStripeObjectResponse:
    """Update the local Stripe mirror from a webhook or bulk import.

    Checkout events may arrive more than once or out of order. For each
    session, preserve the evidence used to rebuild the customer's balance.

    1. Fetch missing items before taking the row lock. An incomplete list
       cannot establish what the customer paid for.
    2. Lock the existing session. Ignore an older unpaid completion after
       a successful payment, or the next rebuild would erase the grant.
    3. Compare the offer in Stripe metadata with the one saved at checkout.
       Reject changed or missing terms on an existing prepaid purchase.
       A fresh import can recover the offer from metadata if no row exists.
    4. Validate the session before writing it. An unpaid session can be
       stored while the customer waits. Only the projection worker grants
       credits, so delivering the event again cannot append a second grant.
    """
    now = synced_at or utcnow()
    payload_data = object_payload.model_dump(mode="json")
    stripe_id = payload_data.get("id")
    if not isinstance(stripe_id, str):
        raise ValueError(f"Stripe {object_type} payload is missing an id")

    api_version = payload_data.get(VERSION_DISCRIMINATOR_FIELD)
    if api_version is not None and not isinstance(api_version, str):
        raise ValueError(
            f"Stripe {object_type} payload contains an invalid api version"
        )

    session = None
    if object_type == "checkout.session":
        session = cast(StripeCheckoutSessionPayload, object_payload)
        if needs_checkout_line_items(session):
            items = await stripe.checkout.Session.list_line_items_async(
                stripe_id,
                limit=100,
                api_key=config.STRIPE_API_KEY,
                stripe_version=api_version,
            )
            payload_data["line_items"] = {
                "object": "list",
                "url": items.url,
                "has_more": False,
                "data": [
                    stripe_object_to_dict(item)
                    async for item in items.auto_paging_iter()
                ],
            }
            if not payload_data["line_items"]["data"]:
                raise ValueError(f"Paid checkout {stripe_id} has no line items")
            session = StripeCheckoutSessionAdapter.validate_python(payload_data)

    # The configured model validates the JSON against the selected versioned field.
    payload_field = OBJECT_TYPE_TO_FIELD.get(object_type, "generic_payload")
    stripe_customer_id = extract_customer_id(payload_data)
    stripe_object = config.BILLING_MODELS.STRIPE_OBJECT(
        stripe_id=stripe_id,
        object_type=object_type,
        livemode=bool(payload_data.get("livemode", livemode)),
        api_version=api_version,
        **{payload_field: payload_data},
        stripe_customer_id=stripe_customer_id,
        internal_user_id=extract_internal_user_id(payload_data),
        sync_status=SyncStatus.CLEAN,
        dirty_since=None,
        latest_event_created_at=latest_event_created_at,
        last_reconciled_at=now,
        next_reconcile_at=None,
        locked_at=None,
        retry_count=0,
        last_error=None,
        remote_created_at=to_datetime(payload_data.get("created")),
        remote_deleted_at=now if payload_data.get("deleted") else None,
        updated_at=now,
    )
    result = PersistedStripeObjectResponse(
        stripe_object_id=stripe_id,
        object_type=object_type,
        stripe_customer_id=stripe_customer_id,
    )
    table = config.BILLING_MODELS.STRIPE_OBJECT
    async with db_connection.transaction(ensure=True):
        if session is not None:
            snapshots = await db_connection.exec(
                select(table)
                .where(table.stripe_id == stripe_id, table.livemode == session.livemode)
                .for_update()
            )
            previous = snapshots[0] if snapshots else None
            if (
                previous
                and previous.checkout_session
                and session.payment_status != "paid"
            ):
                # A late completion event can predate async_payment_succeeded.
                saved = StripeCheckoutSessionAdapter.validate_python(
                    previous.checkout_session
                )
                if saved and saved.payment_status == "paid":
                    return result

            encoded = (session.metadata or {}).get(PREPAID_TERMS_KEY)
            terms = (
                PrepaidTerms.model_validate_json(encoded)
                if encoded is not None
                else None
            )
            if previous:
                original = (
                    PrepaidTerms.model_validate(previous.prepaid_terms)
                    if previous.prepaid_terms is not None
                    else None
                )
                if terms != original:
                    raise ValueError("Prepaid checkout terms changed")
            if terms is not None:
                validate_prepaid_checkout(
                    session,
                    terms,
                    user_id=stripe_object.internal_user_id,
                    stripe_customer_id=stripe_customer_id,
                )
                stripe_object.prepaid_terms = terms

        await db_connection.upsert(
            [stripe_object],
            conflict_fields=(table.stripe_id, table.livemode),
            update_fields=stripe_object_update_fields(
                config,
                include_latest_event_created_at=include_latest_event_created_at,
            ),
        )
    return result


__all__ = [
    "ReloadStripeObject",
    "ReloadStripeObjectPayload",
    "ReloadStripeObjectRequest",
    "ReloadStripeObjectResponse",
    "PersistedStripeObjectResponse",
    "stripe_object_update_fields",
    "upsert_stripe_object_snapshot",
]
