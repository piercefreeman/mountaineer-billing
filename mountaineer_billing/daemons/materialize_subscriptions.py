from __future__ import annotations

from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Protocol, runtime_checkable
from uuid import UUID

from iceaxe import DBConnection, column, delete, or_, select
from iceaxe.mountaineer import DatabaseDependencies
from pydantic import BaseModel, Field
from waymark import Depend, RetryPolicy, Workflow, action, workflow

from mountaineer_billing.config import BillingConfig
from mountaineer_billing.enums import StripeStatus, SyncStatus
from mountaineer_billing.models import PrepaidTerms, UserBillingMixin
from mountaineer_billing.stripe.types import (
    StripeCheckoutSessionPayload,
    StripeInvoicePayload,
    StripePricePayload,
    StripeSubscriptionPayload,
)

from .reload_stripe_object import (
    get_billing_config,
    nested_id as nested_stripe_id,
    to_datetime,
    utcnow,
    validate_prepaid_checkout,
)

if TYPE_CHECKING:
    from mountaineer_billing.stripe.types import StripeInvoiceLine

PROJECTION_SOURCES = ("checkout.session", "invoice", "subscription")


@runtime_checkable
class _LegacyInvoiceLine(Protocol):
    @property
    def price(self) -> StripePricePayload: ...


def invoice_line_price(line: StripeInvoiceLine) -> tuple[str | None, int | None]:
    """Invoice lines switched from price to pricing.price_details in Basil."""
    if isinstance(line, _LegacyInvoiceLine):
        if line.price is None:
            return None, None
        return line.price.id, line.price.unit_amount

    pricing = line.pricing
    if pricing is None or pricing.price_details is None:
        return None, None
    amount = pricing.unit_amount_decimal
    unit = (
        int(amount)
        if amount is not None and amount == amount.to_integral_value()
        else None
    )
    return nested_stripe_id(pricing.price_details.price), unit


def invoice_is_paid(payload: StripeInvoicePayload) -> bool:
    if payload is None:
        return False

    # `paid` existed on older invoice payloads, while newer versions reliably
    # expose the invoice lifecycle through `status`.
    paid = getattr(payload, "paid", None)
    if isinstance(paid, bool):
        return paid

    return payload.status == "paid"


def safe_stripe_status(value: object) -> StripeStatus | None:
    if not isinstance(value, str):
        return None
    try:
        return StripeStatus(value)
    except ValueError:
        return None


def subscription_period_start(payload: StripeSubscriptionPayload) -> datetime | None:
    if payload is None:
        return None

    # `current_period_start` exists on older subscription payloads but was removed
    # from the top-level object in newer API versions. Keep the direct access on
    # `items.data[*]`, and use `getattr` only for the version-skewed top-level field.
    direct = to_datetime(getattr(payload, "current_period_start", None))
    if direct:
        return direct

    items = payload.items.data if payload.items else ()
    if items:
        return to_datetime(getattr(items[0], "current_period_start", None))

    return None


def subscription_period_end(payload: StripeSubscriptionPayload) -> datetime | None:
    if payload is None:
        return None

    # `current_period_end` has the same version split as `current_period_start`.
    direct = to_datetime(getattr(payload, "current_period_end", None))
    if direct:
        return direct

    items = payload.items.data if payload.items else ()
    if items:
        return to_datetime(getattr(items[0], "current_period_end", None))

    return None


class MaterializeSubscriptionsRequest(BaseModel):
    stripe_customer_id: str
    internal_user_id: UUID | None = None


class LoadMaterializationContextResponse(BaseModel):
    stripe_customer_id: str
    internal_user_id: UUID | None = None
    user_id: UUID
    checkout_sessions: list[StripeCheckoutSessionPayload] = Field(default_factory=list)
    prepaid_terms: dict[str, PrepaidTerms] = Field(default_factory=dict)
    source_versions: dict[str, datetime | None] = Field(default_factory=dict)
    invoices: list[StripeInvoicePayload] = Field(default_factory=list)
    subscriptions: list[StripeSubscriptionPayload] = Field(default_factory=list)
    product_ids_by_price: dict[str, str] = Field(default_factory=dict)

    def product_for(self, stripe_price_id: str) -> str:
        try:
            return self.product_ids_by_price[stripe_price_id]
        except KeyError as exc:
            raise ValueError(
                f"Local plan not found for stripe price {stripe_price_id}"
            ) from exc

    def validated_prepaid_terms(
        self, session: StripeCheckoutSessionPayload
    ) -> PrepaidTerms | None:
        """Resolve a paid session against the account being rebuilt.

        The caller skips unpaid sessions. For a generic checkout there are
        no saved terms, so the caller looks up the price in the catalog.
        For a prepaid purchase, recheck ownership and payment even when the
        webhook already succeeded. A later replay can target a different
        account, and the catalog may have changed since purchase.

        Let validation errors abort the rebuild. Treating a mismatch as
        missing terms would grant the current pack to the wrong account.
        """
        if session is None:
            return None
        terms = self.prepaid_terms.get(session.id)
        if terms is None:
            return None

        return validate_prepaid_checkout(
            session,
            terms,
            user_id=self.user_id,
            stripe_customer_id=self.stripe_customer_id,
        )


class CheckoutSessionMaterializedRecord(BaseModel):
    stripe_checkout_session_id: str
    stripe_payment_intent_id: str | None = None
    stripe_subscription_id: str | None = None
    stripe_customer_id: str | None = None
    user_id: UUID


class SubscriptionMaterializedRecord(BaseModel):
    stripe_subscription_id: str
    stripe_status: StripeStatus | None = None
    stripe_current_period_start: datetime | None = None
    stripe_current_period_end: datetime | None = None
    stripe_checkout_session_id: str | None = None
    user_id: UUID


class ResourceAccessMaterializedRecord(BaseModel):
    started_datetime: datetime | None = None
    ended_datetime: datetime | None = None
    stripe_subscription_id: str | None = None
    is_perpetual: bool = False
    is_trial: bool = False
    quota_renews_at: datetime | None = None
    prepaid_units: dict[str, int] | None = None
    prorated_usage: float = 1.0
    stripe_price_id: str | None = None
    stripe_product_id: str | None = None
    product_id: str
    user_id: UUID


class PaymentMaterializedRecord(BaseModel):
    paid_amount: int
    total_price_amount: int
    price_ratio: float
    stripe_subscription_id: str | None = None
    stripe_customer_id: str
    stripe_price_id: str
    stripe_invoice_id: str | None = None
    user_id: UUID

    @classmethod
    def from_line(
        cls,
        context: LoadMaterializationContextResponse,
        *,
        price_id: str,
        amount: int,
        unit_amount: int | None,
        quantity: int | None,
        invoice_id: str | None,
        subscription_id: str | None = None,
    ) -> PaymentMaterializedRecord:
        total = (
            unit_amount * (1 if quantity is None else quantity)
            if unit_amount is not None
            else amount
        )
        return cls(
            user_id=context.user_id,
            stripe_customer_id=context.stripe_customer_id,
            stripe_subscription_id=subscription_id,
            stripe_invoice_id=invoice_id,
            stripe_price_id=price_id,
            paid_amount=amount,
            total_price_amount=total,
            price_ratio=amount / total if total else 1.0,
        )


class MaterializedSubscriptionState(BaseModel):
    stripe_customer_id: str
    user_id: UUID
    source_versions: dict[str, datetime | None] = Field(default_factory=dict)
    checkout_sessions: list[CheckoutSessionMaterializedRecord] = Field(
        default_factory=list
    )
    subscriptions: list[SubscriptionMaterializedRecord] = Field(default_factory=list)
    resource_access: list[ResourceAccessMaterializedRecord] = Field(
        default_factory=list
    )
    payments: list[PaymentMaterializedRecord] = Field(default_factory=list)

    def add_invoices(self, context: LoadMaterializationContextResponse) -> set[str]:
        """Account for paid invoice lines before considering Checkout payments."""
        paid_invoices: set[str] = set()
        for invoice in context.invoices:
            if invoice is None or not invoice.id or not invoice_is_paid(invoice):
                continue
            if not invoice.lines or invoice.lines.has_more:
                raise ValueError(f"Incomplete invoice lines for {invoice.id}")
            # Subscription links moved from the invoice to individual line parents.
            subscription_id = nested_stripe_id(getattr(invoice, "subscription", None))
            seen_lines: set[str] = set()
            for line in invoice.lines.data:
                if line.id in seen_lines:
                    continue
                seen_lines.add(line.id)
                price_id, unit_amount = invoice_line_price(line)
                if not price_id:
                    continue
                parent = None if isinstance(line, _LegacyInvoiceLine) else line.parent
                details = parent.subscription_item_details if parent else None
                line_subscription = nested_stripe_id(line.subscription) or (
                    nested_stripe_id(details.subscription) if details else None
                )
                self.payments.append(
                    PaymentMaterializedRecord.from_line(
                        context,
                        price_id=price_id,
                        amount=line.amount,
                        unit_amount=unit_amount,
                        quantity=line.quantity,
                        invoice_id=invoice.id,
                        subscription_id=line_subscription or subscription_id,
                    )
                )
                paid_invoices.add(invoice.id)
        return paid_invoices

    def add_checkouts(
        self, context: LoadMaterializationContextResponse, paid_invoices: set[str]
    ) -> dict[str, str]:
        """Fulfill one-time purchases and link recurring sessions to subscriptions."""
        checkout_session_by_subscription: dict[str, str] = {}
        for session in context.checkout_sessions:
            if session is None:
                continue

            checkout_session_id = session.id
            stripe_subscription_id = nested_stripe_id(session.subscription)
            self.checkout_sessions.append(
                CheckoutSessionMaterializedRecord(
                    stripe_checkout_session_id=checkout_session_id,
                    stripe_payment_intent_id=nested_stripe_id(session.payment_intent),
                    stripe_subscription_id=stripe_subscription_id,
                    stripe_customer_id=context.stripe_customer_id,
                    user_id=context.user_id,
                )
            )
            if stripe_subscription_id:
                checkout_session_by_subscription[stripe_subscription_id] = (
                    checkout_session_id
                )

            if session.payment_status != "paid":
                continue
            terms = context.validated_prepaid_terms(session)
            if stripe_subscription_id or session.mode != "payment":
                continue
            if (
                not session.line_items
                or session.line_items.has_more
                or not session.line_items.data
            ):
                raise ValueError(f"Incomplete checkout items for {session.id}")
            invoice_id = nested_stripe_id(session.invoice)
            seen_checkout_lines: set[str] = set()
            for item in session.line_items.data:
                if item.id in seen_checkout_lines:
                    continue
                seen_checkout_lines.add(item.id)
                price = item.price
                if price is None:
                    raise ValueError(f"Checkout item {item.id} has no price")

                # An invoice supersedes Checkout for accounting, but never for fulfillment.
                if invoice_id not in paid_invoices:
                    self.payments.append(
                        PaymentMaterializedRecord.from_line(
                            context,
                            price_id=price.id,
                            amount=item.amount_total,
                            unit_amount=price.unit_amount,
                            quantity=item.quantity,
                            invoice_id=invoice_id,
                        )
                    )
                quantity = 1 if item.quantity is None else item.quantity
                if quantity <= 0:
                    continue
                self.resource_access.append(
                    ResourceAccessMaterializedRecord(
                        started_datetime=to_datetime(session.created),
                        is_perpetual=True,
                        prepaid_units={terms.metered_id: terms.units}
                        if terms
                        else None,
                        prorated_usage=float(quantity),
                        stripe_price_id=price.id,
                        stripe_product_id=nested_stripe_id(price.product),
                        product_id=terms.product_id
                        if terms
                        else context.product_for(price.id),
                        user_id=context.user_id,
                    )
                )
        return checkout_session_by_subscription

    def add_subscriptions(
        self,
        context: LoadMaterializationContextResponse,
        checkout_session_by_subscription: dict[str, str],
    ) -> None:
        """Preserve plan history but issue quota only for eligible items."""
        for payload in context.subscriptions:
            if payload is None:
                continue

            stripe_subscription_id = payload.id
            self.subscriptions.append(
                SubscriptionMaterializedRecord(
                    stripe_subscription_id=stripe_subscription_id,
                    stripe_status=safe_stripe_status(payload.status),
                    stripe_current_period_start=subscription_period_start(payload),
                    stripe_current_period_end=subscription_period_end(payload),
                    stripe_checkout_session_id=checkout_session_by_subscription.get(
                        stripe_subscription_id
                    ),
                    user_id=context.user_id,
                )
            )

            if (
                payload.status not in (StripeStatus.ACTIVE, StripeStatus.TRIALING)
                or not payload.items
            ):
                continue
            if payload.items.has_more:
                raise ValueError(f"Incomplete subscription items for {payload.id}")

            seen_items: set[str] = set()
            for item in payload.items.data:
                quantity = 1 if item.quantity is None else item.quantity
                if quantity <= 0 or item.id in seen_items:
                    continue
                seen_items.add(item.id)
                price = item.price
                # Newer schemas moved periods onto each item. Annual plans still renew quota monthly.
                recurring = price.recurring
                monthly = (
                    recurring
                    and recurring.interval == "month"
                    and recurring.interval_count == 1
                )
                self.resource_access.append(
                    ResourceAccessMaterializedRecord(
                        started_datetime=to_datetime(
                            getattr(item, "current_period_start", None)
                        )
                        or subscription_period_start(payload),
                        quota_renews_at=(
                            to_datetime(getattr(item, "current_period_end", None))
                            or subscription_period_end(payload)
                        )
                        if monthly
                        else None,
                        ended_datetime=to_datetime(payload.ended_at),
                        stripe_subscription_id=stripe_subscription_id,
                        stripe_price_id=price.id,
                        stripe_product_id=nested_stripe_id(price.product),
                        product_id=context.product_for(price.id),
                        is_trial=payload.status == StripeStatus.TRIALING,
                        prorated_usage=float(quantity),
                        user_id=context.user_id,
                    )
                )


class MaterializeSubscriptionsResponse(BaseModel):
    stripe_customer_id: str
    user_id: UUID
    checkout_session_count: int = 0
    subscription_count: int = 0
    resource_access_count: int = 0
    payment_count: int = 0


@workflow
class MaterializeSubscriptions(Workflow):
    """
    Rebuild one customer's derived billing projections from the raw Stripe mirror.

    This workflow treats ``StripeObject`` as the canonical local copy of Stripe data
    and rebuilds the application-facing billing tables from scratch for a single
    Stripe customer. The goal is not to patch individual rows in place; it is to
    make the derived tables converge on the full state implied by the clean mirror.

    The workflow is intentionally customer-scoped. That keeps the action inputs
    small, makes replays predictable, and preserves the operational model implied
    by ``BillingProjectionState`` where projection work is tracked per Stripe
    customer rather than globally.

    The orchestration is split into three steps:

    1. ``load_materialization_context`` resolves the local user, verifies there are
       no non-clean raw mirror rows for that customer, and gathers the clean Stripe
       payloads plus local price mappings needed for projection.
    2. ``build_materialized_subscription_state`` derives the replacement checkout
       session, subscription, resource access, and payment rows entirely in memory.
    3. ``persist_materialized_subscription_state`` swaps the user's materialized
       tables inside one transaction and marks ``BillingProjectionState`` clean.

    This gives us a clear separation between workflow control flow, pure
    projection logic, and database writes. It also makes the daemon suitable for
    direct use after webhook processing, manual replays, or future batch drivers
    that iterate dirty customers.
    """

    async def run(  # type: ignore[override]
        self,
        *,
        stripe_customer_id: str,
        internal_user_id: UUID | None = None,
    ) -> MaterializeSubscriptionsResponse:
        context = await self.run_action(
            load_materialization_context(
                MaterializeSubscriptionsRequest(
                    stripe_customer_id=stripe_customer_id,
                    internal_user_id=internal_user_id,
                )
            ),
            retry=RetryPolicy(attempts=3, backoff_seconds=5),
            timeout=timedelta(seconds=30),
        )
        materialized_state = await self.run_action(
            build_materialized_subscription_state(context),
            retry=RetryPolicy(attempts=3, backoff_seconds=5),
            timeout=timedelta(seconds=30),
        )
        return await self.run_action(
            persist_materialized_subscription_state(materialized_state),
            retry=RetryPolicy(attempts=3, backoff_seconds=5),
            timeout=timedelta(seconds=30),
        )


@action
async def load_materialization_context(
    request: MaterializeSubscriptionsRequest,
    config: BillingConfig = Depend(get_billing_config),  # type: ignore[assignment]
    db_connection: DBConnection = Depend(DatabaseDependencies.get_db_connection),  # type: ignore[assignment]
) -> LoadMaterializationContextResponse:
    """Load the clean Stripe mirror rows needed for one-customer projection."""

    stripe_object_query = select(config.BILLING_MODELS.STRIPE_OBJECT).where(
        config.BILLING_MODELS.STRIPE_OBJECT.stripe_customer_id
        == request.stripe_customer_id
    )
    stripe_objects = await db_connection.exec(stripe_object_query)

    blocking_objects = [
        stripe_object
        for stripe_object in stripe_objects
        if stripe_object.sync_status != SyncStatus.CLEAN
    ]
    if blocking_objects:
        blocking_ids = ", ".join(
            stripe_object.stripe_id for stripe_object in blocking_objects[:5]
        )
        raise ValueError(
            "Cannot materialize subscriptions while stripe objects are still dirty "
            f"for customer {request.stripe_customer_id}: {blocking_ids}"
        )

    projection_state_query = select(config.BILLING_MODELS.PROJECTION_STATE).where(
        config.BILLING_MODELS.PROJECTION_STATE.stripe_customer_id
        == request.stripe_customer_id
    )
    projection_states = await db_connection.exec(projection_state_query)
    projection_state = projection_states[0] if projection_states else None

    discovered_internal_user_id = next(
        (
            stripe_object.internal_user_id
            for stripe_object in stripe_objects
            if stripe_object.internal_user_id is not None
        ),
        None,
    )
    internal_user_id = (
        request.internal_user_id
        or (
            projection_state.internal_user_id
            if projection_state and projection_state.internal_user_id is not None
            else None
        )
        or discovered_internal_user_id
    )

    user = await find_user_for_customer(
        stripe_customer_id=request.stripe_customer_id,
        internal_user_id=internal_user_id,
        config=config,
        db_connection=db_connection,
    )
    if user is None:
        raise ValueError(
            "Could not find local user for stripe customer "
            f"{request.stripe_customer_id}"
        )

    prices = config.BILLING_MODELS.PRODUCT_PRICE
    product_prices = await db_connection.exec(
        select((prices.stripe_price_id, prices.product_id))
    )

    return LoadMaterializationContextResponse(
        stripe_customer_id=request.stripe_customer_id,
        internal_user_id=user.id,
        user_id=user.id,
        checkout_sessions=[
            stripe_object.checkout_session
            for stripe_object in stripe_objects
            if stripe_object.checkout_session is not None
        ],
        prepaid_terms={
            obj.stripe_id: obj.prepaid_terms
            for obj in stripe_objects
            if obj.prepaid_terms is not None
        },
        source_versions={
            obj.stripe_id: obj.last_reconciled_at
            for obj in stripe_objects
            if obj.object_type in PROJECTION_SOURCES
        },
        invoices=[
            stripe_object.invoice
            for stripe_object in stripe_objects
            if stripe_object.invoice is not None
        ],
        subscriptions=[
            stripe_object.subscription
            for stripe_object in stripe_objects
            if stripe_object.subscription is not None
        ],
        product_ids_by_price=dict(product_prices),
    )


@action
async def build_materialized_subscription_state(
    context: LoadMaterializationContextResponse,
) -> MaterializedSubscriptionState:
    """Derive the full replacement billing projection for one customer."""

    state = MaterializedSubscriptionState(
        stripe_customer_id=context.stripe_customer_id,
        user_id=context.user_id,
        source_versions=context.source_versions,
    )
    paid_invoices = state.add_invoices(context)
    checkout_sessions = state.add_checkouts(context, paid_invoices)
    state.add_subscriptions(context, checkout_sessions)
    return state


@action
async def persist_materialized_subscription_state(
    state: MaterializedSubscriptionState,
    config: BillingConfig = Depend(get_billing_config),  # type: ignore[assignment]
    db_connection: DBConnection = Depend(DatabaseDependencies.get_db_connection),  # type: ignore[assignment]
) -> MaterializeSubscriptionsResponse:
    """Replace one customer's billing rows without losing newer purchases.

    One worker can read an unpaid checkout, pause, and resume after a
    second worker has already granted the credits. Locking the user alone
    would serialize the writes but still let the older result win.

    1. Lock the user and verify the Stripe customer link.
    2. Compare the source timestamps used to build this result with the
       current mirror. If they differ, rebuild under the lock.
    3. Replace the Stripe projections and mark the customer clean in one
       transaction. Keep local grants, refill receipts and usage intact.
    """

    now = utcnow()
    projection_state = config.BILLING_MODELS.PROJECTION_STATE(
        stripe_customer_id=state.stripe_customer_id,
        internal_user_id=state.user_id,
        projection_status=SyncStatus.CLEAN,
        dirty_since=None,
        last_projected_at=now,
        next_project_at=None,
        locked_at=None,
        retry_count=0,
        last_error=None,
        updated_at=now,
    )

    async with db_connection.transaction():
        users = config.BILLING_MODELS.USER
        rows = await db_connection.exec(
            select(users).where(users.id == state.user_id).for_update()
        )
        if not rows:
            raise ValueError(f"User {state.user_id} was not found")
        user = rows[0]
        if (
            user.stripe_customer_id
            and user.stripe_customer_id != state.stripe_customer_id
        ):
            raise ValueError("Stripe customer does not match the linked user")
        if not user.stripe_customer_id:
            user.stripe_customer_id = state.stripe_customer_id
            await db_connection.update([user])
        # Lock the same customer row as snapshot writers until the replacement commits.
        await db_connection.upsert(
            [projection_state],
            conflict_fields=(
                config.BILLING_MODELS.PROJECTION_STATE.stripe_customer_id,
            ),
            update_fields=(
                config.BILLING_MODELS.PROJECTION_STATE.internal_user_id,
                config.BILLING_MODELS.PROJECTION_STATE.projection_status,
                config.BILLING_MODELS.PROJECTION_STATE.dirty_since,
                config.BILLING_MODELS.PROJECTION_STATE.last_projected_at,
                config.BILLING_MODELS.PROJECTION_STATE.next_project_at,
                config.BILLING_MODELS.PROJECTION_STATE.locked_at,
                config.BILLING_MODELS.PROJECTION_STATE.retry_count,
                config.BILLING_MODELS.PROJECTION_STATE.last_error,
                config.BILLING_MODELS.PROJECTION_STATE.updated_at,
            ),
        )

        mirror = config.BILLING_MODELS.STRIPE_OBJECT
        sources = await db_connection.exec(
            select(
                (mirror.stripe_id, mirror.last_reconciled_at, mirror.sync_status)
            ).where(
                mirror.stripe_customer_id == state.stripe_customer_id,
                or_(
                    column(mirror.object_type).in_(PROJECTION_SOURCES),
                    mirror.sync_status != SyncStatus.CLEAN,
                ),
            )
        )
        versions = {key: timestamp for key, timestamp, _ in sources}
        if versions != state.source_versions or any(
            status != SyncStatus.CLEAN for _, _, status in sources
        ):
            context = await load_materialization_context(
                MaterializeSubscriptionsRequest(
                    stripe_customer_id=state.stripe_customer_id,
                    internal_user_id=state.user_id,
                ),
                config,
                db_connection,
            )
            state = await build_materialized_subscription_state(context)
        # Rebuild only Stripe projections. Local grants have no Stripe provenance.
        resource = config.BILLING_MODELS.RESOURCE_ACCESS
        await db_connection.exec(
            delete(resource).where(
                resource.user_id == state.user_id,
                or_(
                    column(resource.stripe_subscription_id).is_not(None),
                    column(resource.stripe_price_id).is_not(None),
                ),
            )
        )
        await db_connection.exec(
            delete(config.BILLING_MODELS.SUBSCRIPTION).where(
                config.BILLING_MODELS.SUBSCRIPTION.user_id == state.user_id
            )
        )
        await db_connection.exec(
            delete(config.BILLING_MODELS.PAYMENT).where(
                config.BILLING_MODELS.PAYMENT.user_id == state.user_id
            )
        )
        await db_connection.exec(
            delete(config.BILLING_MODELS.CHECKOUT_SESSION).where(
                config.BILLING_MODELS.CHECKOUT_SESSION.user_id == state.user_id
            )
        )

        if state.checkout_sessions:
            await db_connection.insert(
                [
                    config.BILLING_MODELS.CHECKOUT_SESSION(
                        **checkout_session.model_dump()
                    )
                    for checkout_session in state.checkout_sessions
                ]
            )
        if state.subscriptions:
            await db_connection.insert(
                [
                    config.BILLING_MODELS.SUBSCRIPTION(**subscription.model_dump())
                    for subscription in state.subscriptions
                ]
            )
        if state.resource_access:
            await db_connection.insert(
                [
                    config.BILLING_MODELS.RESOURCE_ACCESS(
                        **resource_access.model_dump()
                    )
                    for resource_access in state.resource_access
                ]
            )
        if state.payments:
            await db_connection.insert(
                [
                    config.BILLING_MODELS.PAYMENT(**payment.model_dump())
                    for payment in state.payments
                ]
            )

    return MaterializeSubscriptionsResponse(
        stripe_customer_id=state.stripe_customer_id,
        user_id=state.user_id,
        checkout_session_count=len(state.checkout_sessions),
        subscription_count=len(state.subscriptions),
        resource_access_count=len(state.resource_access),
        payment_count=len(state.payments),
    )


async def find_user_for_customer(
    *,
    stripe_customer_id: str,
    internal_user_id: UUID | None,
    config: BillingConfig,
    db_connection: DBConnection,
) -> UserBillingMixin | None:
    if internal_user_id:
        users = await db_connection.exec(
            select(config.BILLING_MODELS.USER).where(
                config.BILLING_MODELS.USER.id == internal_user_id
            )
        )
        if users:
            return users[0]

    users = await db_connection.exec(
        select(config.BILLING_MODELS.USER).where(
            config.BILLING_MODELS.USER.stripe_customer_id == stripe_customer_id
        )
    )
    return users[0] if users else None
