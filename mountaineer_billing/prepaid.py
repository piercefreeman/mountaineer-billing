"""Prepaid usage and opt-in off-session refills for one account and meter."""

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

import stripe
from iceaxe import DBConnection, func, select

from mountaineer_auth import UserAuthMixin

from mountaineer_billing import models
from mountaineer_billing.config import BillingConfig
from mountaineer_billing.dependencies.allocation import (
    get_user_allocation_metered,
    get_user_resources,
)
from mountaineer_billing.dependencies.stripe import (
    create_checkout_session,
    stripe_customer_id_for_user,
    stripe_price_id_for_product,
)
from mountaineer_billing.enums import PriceBillingInterval, SyncStatus
from mountaineer_billing.exceptions import ResourceExhausted
from mountaineer_billing.logging import LOGGER
from mountaineer_billing.metered import claim_usage, lock_meter, metered_atomic_increase
from mountaineer_billing.products import (
    LicensedProduct,
    MeteredIDBase,
    Price,
    PriceIDBase,
    ProductIDBase,
)


@dataclass(frozen=True)
class Prepaid:
    """An account's permanent units. Use a dedicated connection for usage()."""

    config: BillingConfig
    db: DBConnection
    user: models.UserBillingMixin
    metered_id: MeteredIDBase

    async def balance(self) -> int:
        resources = await get_user_resources(self.config, self.db, self.user)
        allocated = get_user_allocation_metered(self.config, resources)
        units = allocated[self.metered_id].perpetual
        receipts = self.config.BILLING_MODELS.REFILL_PAYMENT
        if receipts is not None:
            [paid] = await self.db.exec(
                select(func.sum(receipts.units)).where(
                    receipts.user_id == self.user.id,
                    receipts.metered_id == self.metered_id,
                )
            )
            units += int(paid or 0)
        usage = self.config.BILLING_MODELS.METERED_USAGE
        [used] = await self.db.exec(
            select(func.sum(usage.metered_usage)).where(
                usage.user_id == self.user.id,
                usage.metered_id == self.metered_id,
                usage.is_perpetual == True,  # noqa: E712
            )
        )
        return max(0, units - int(used or 0))

    @asynccontextmanager
    async def usage(
        self,
        *,
        minimum: int = 1,
        cap_at_balance: bool = False,
        operation_id: UUID | None = None,
    ) -> AsyncIterator[Callable[[int], int]]:
        """Check funds before work and debit actual usage on success.

        Reusing a committed operation_id raises UsageAlreadyRecorded before
        entering the block. Unkeyed calls each count as separate work.
        """
        if type(minimum) is not int or minimum <= 0:
            raise ValueError("minimum must be a positive integer")
        async with self.db.transaction():
            await lock_meter(self.db, self.user, self.metered_id)
            if operation_id is not None:
                await claim_usage(
                    self.config, self.db, self.user, self.metered_id, operation_id
                )
            available = await self.balance()
            if available < minimum:
                raise ResourceExhausted(f"Insufficient {self.metered_id} credits")
            remaining = available

            def debit(units: int) -> int:
                nonlocal remaining
                if type(units) is not int or units < 0:
                    raise ValueError("units must be a nonnegative integer")
                if units > remaining and not cap_at_balance:
                    raise ResourceExhausted(f"Insufficient {self.metered_id} credits")
                charged = min(units, remaining)
                remaining -= charged
                return charged

            yield debit
            if remaining == available:
                return
            await metered_atomic_increase(
                user=self.user,
                metered_id=self.metered_id,
                metered_date=datetime.now(UTC).date(),
                value=available - remaining,
                is_perpetual=True,
                db_connection=self.db,
                config=self.config,
            )

        # Only a committed debit may trigger a payment. A payment outage cannot
        # undo work the caller has already paid for.
        if self.config.BILLING_MODELS.AUTO_REFILL is not None:
            try:
                await self.check_refill()
            except Exception:
                LOGGER.exception("Could not complete prepaid refill")

    async def refill_status(self, *, lock: bool = False) -> models.AutoRefill | None:
        """Read the authorization server-side. Do not expose Stripe IDs to clients."""
        table = self.config.BILLING_MODELS.AUTO_REFILL
        if table is None:
            return None
        query = select(table).where(
            table.user_id == self.user.id, table.metered_id == self.metered_id
        )
        rows = await self.db.exec(query.for_update() if lock else query)
        return rows[0] if rows else None

    def _credit_pack(
        self, product_id: ProductIDBase, price_id: PriceIDBase
    ) -> tuple[Price, int]:
        """Resolve the same offer for a manual purchase or a refill.

        A pack must grant positive units to this meter alone. A bundle
        would leave the other meters uncredited. Require a paid one-time
        price so a request to top up cannot start a subscription.
        """
        product = next(
            (p for p in self.config.BILLING_PRODUCTS if p.id == product_id), None
        )
        if not isinstance(product, LicensedProduct) or len(product.entitlements) != 1:
            raise ValueError("Choose a single-meter credit pack")
        allocation = product.entitlements[0]
        if allocation.asset != self.metered_id or allocation.quantity <= 0:
            raise ValueError("Expected a positive credit allocation for this meter")

        price = next((p for p in product.prices if p.id == price_id), None)
        if not price or price.frequency != PriceBillingInterval.ONETIME:
            raise ValueError("Invalid one-time price for this meter")
        if price.cost <= 0 or not price.currency.strip():
            raise ValueError("Expected a positive pack price and currency")
        return price, allocation.quantity

    async def checkout(
        self,
        *,
        product_id: ProductIDBase,
        price_id: PriceIDBase,
        success_url: str,
        cancel_url: str,
        operation_id: UUID | None = None,
    ) -> str:
        """Return a hosted payment URL for one pack.

        1. Resolve the pack, synced Stripe price and signed-in customer.
           Save the agreed unit count with the price. A pack can change
           between the time the user opens Checkout and the time they pay.
        2. Check the customer, total and currency returned by Stripe before
           redirecting. A stale price mapping could charge the wrong amount.
        3. Store the offer under the session ID. Retrying with the same
           operation_id can return an already paid session, so leave any
           existing snapshot intact.

        Opening the URL or returning from Stripe grants no units. The
        worker credits the account after verifying the paid session.
        """
        if not self.config.stripe_configured:
            raise ValueError("Prepaid checkout is not configured")
        if not isinstance(self.user, UserAuthMixin):
            raise ValueError("Checkout requires an authenticated user")
        price, units = self._credit_pack(product_id, price_id)
        stripe_price_id = await stripe_price_id_for_product(
            self.db, self.config, product_id, price
        )
        customer = await stripe_customer_id_for_user(self.user, self.config, self.db)
        terms = models.PrepaidTerms(
            user_id=str(self.user.id),
            stripe_customer_id=customer,
            stripe_price_id=stripe_price_id,
            product_id=product_id,
            price_id=price.id,
            metered_id=self.metered_id,
            units=units,
            amount=price.cost,
            currency=price.currency.lower(),
        )
        session = await create_checkout_session(
            self.config,
            self.user,
            customer,
            stripe_price_ids=[stripe_price_id],
            mode="payment",
            success_url=success_url,
            cancel_url=cancel_url,
            operation_id=operation_id,
            prepaid_terms=terms,
        )
        if not session.url:
            raise ValueError("Missing Stripe Checkout URL")
        if session.customer != customer or not terms.matches_amount(
            session.amount_total, session.currency
        ):
            raise ValueError("Stripe Checkout does not match the prepaid offer")
        table = self.config.BILLING_MODELS.STRIPE_OBJECT
        await self.db.upsert(
            [
                table(
                    stripe_id=session.id,
                    object_type="checkout.session",
                    livemode=session.livemode,
                    prepaid_terms=terms,
                    stripe_customer_id=customer,
                    internal_user_id=self.user.id,
                    sync_status=SyncStatus.CLEAN,
                )
            ],
            conflict_fields=(table.stripe_id, table.livemode),
        )
        return session.url

    async def setup_refill(
        self,
        *,
        product_id: ProductIDBase,
        price_id: PriceIDBase,
        threshold: int,
        terms: str,
        success_url: str,
        cancel_url: str,
    ) -> str:
        """Return a hosted card setup URL. Only the latest completed setup can opt in."""
        table = self.config.BILLING_MODELS.AUTO_REFILL
        if table is None or not self.config.stripe_configured:
            raise ValueError("Auto-refill is not configured")
        if not terms.strip() or not isinstance(self.user, UserAuthMixin):
            raise ValueError(
                "Card setup requires an authenticated user and consent terms"
            )
        price, units = self._credit_pack(product_id, price_id)
        if type(threshold) is not int or not 0 < threshold <= units:
            raise ValueError("Threshold must be between one and the pack quantity")

        customer = await stripe_customer_id_for_user(self.user, self.config, self.db)
        async with self.db.transaction():
            # Serialize setup even before the first authorization exists.
            users = self.config.BILLING_MODELS.USER
            await self.db.exec(
                select(users).where(users.id == self.user.id).for_update()
            )
            current = await self.refill_status(lock=True)
            if current and (current.enabled or current.pending_intent_id):
                raise ValueError("Auto-refill already active or processing")
            session = await stripe.checkout.Session.create_async(
                mode="setup",
                customer=customer,
                client_reference_id=str(self.user.id),
                payment_method_types=["card"],
                custom_text={"submit": {"message": terms}},
                metadata={
                    "meter": str(self.metered_id),
                    "threshold": str(threshold),
                    "amount": str(price.cost),
                    "currency": price.currency,
                    "units": str(units),
                },
                success_url=success_url,
                cancel_url=cancel_url,
                api_key=self.config.STRIPE_API_KEY,
            )
            if not session.url:
                raise ValueError("Missing Stripe setup URL")
            if current:
                await self.db.delete([current])
            await self.db.insert(
                [
                    table(
                        user_id=self.user.id,
                        metered_id=self.metered_id,
                        product_id=product_id,
                        price_id=price.id,
                        amount=price.cost,
                        currency=price.currency.lower(),
                        units=units,
                        threshold=threshold,
                        setup_session_id=session.id,
                    )
                ]
            )
        return session.url

    async def disable_refill(self) -> None:
        """Invalidate outstanding setup links. Already submitted payments may settle."""
        async with self.db.transaction():
            refill = await self.refill_status(lock=True)
            if refill:
                refill.payment_method_id = None
                refill.setup_session_id = None
                refill.failed = False
                await self.db.update([refill])

    async def check_refill(self) -> None:
        """Start at most one new payment below the threshold."""
        async with self.db.transaction():
            refill = await self.refill_status(lock=True)
            if not refill or not refill.enabled or refill.pending_intent_id:
                return
            if await self.balance() >= refill.threshold:
                return
            if not self.user.stripe_customer_id or not self.config.stripe_configured:
                raise ValueError("Missing Stripe customer or configuration")
            # Creation does not charge the card. Commit the payment ID first so
            # a worker crash or a lost confirmation can be reconciled safely.
            intent = await stripe.PaymentIntent.create_async(
                customer=self.user.stripe_customer_id,
                payment_method=refill.payment_method_id,
                payment_method_types=["card"],
                amount=refill.amount,
                currency=refill.currency,
                api_key=self.config.STRIPE_API_KEY,
            )
            refill.pending_intent_id = intent.id
            await self.db.update([refill])
        await self._confirm(intent)

    def _validate_intent(
        self, refill: models.AutoRefill, intent: stripe.PaymentIntent
    ) -> None:
        """Check a pending refill before confirming it and again at settlement.

        The caller has matched the intent ID. Check the linked customer
        and the amount and currency agreed to at opt-in. A catalog change
        must never increase a recurring charge. On mismatch, raise before
        clearing the pending ID so a retry cannot start a second payment.
        """
        customer = self.user.stripe_customer_id
        if not customer or intent.customer != customer:
            raise ValueError("Refill payment mismatch for customer")
        if intent.amount != refill.amount or intent.currency != refill.currency:
            raise ValueError("Refill payment mismatch")

    async def _confirm(self, intent: stripe.PaymentIntent) -> None:
        # The user can disable refills while Stripe creates or retrieves the intent.
        refill = await self.refill_status()
        if not refill or refill.pending_intent_id != intent.id:
            return
        self._validate_intent(refill, intent)
        if not refill.enabled:
            canceled = await stripe.PaymentIntent.cancel_async(
                intent.id, api_key=self.config.STRIPE_API_KEY
            )
            await self._settle(canceled)
            return
        try:
            result = await stripe.PaymentIntent.confirm_async(
                intent.id,
                api_key=self.config.STRIPE_API_KEY,
                off_session=True,
                error_on_requires_action=True,
                idempotency_key=f"refill-{intent.id}",
            )
        except stripe.StripeError:
            # Never infer whether money moved from a transport exception.
            result = await stripe.PaymentIntent.retrieve_async(
                intent.id, api_key=self.config.STRIPE_API_KEY
            )
        await self._settle(result)

    async def reconcile_refill(self) -> None:
        """Recover a pending payment without creating another PaymentIntent."""
        refill = await self.refill_status()
        if not refill or not refill.pending_intent_id:
            return
        intent = await stripe.PaymentIntent.retrieve_async(
            refill.pending_intent_id, api_key=self.config.STRIPE_API_KEY
        )
        if intent.status == "requires_confirmation":
            await self._confirm(intent)
        else:
            await self._settle(intent)

    async def _settle(self, intent: stripe.PaymentIntent) -> None:
        async with self.db.transaction():
            refill = await self.refill_status(lock=True)
            if not refill or refill.pending_intent_id != intent.id:
                return
            self._validate_intent(refill, intent)
            if intent.status == "succeeded":
                if intent.amount_received != refill.amount:
                    raise ValueError("Incorrect refill amount received")
                payments = self.config.BILLING_MODELS.REFILL_PAYMENT
                assert payments is not None
                await self.db.insert(
                    [
                        payments(
                            user_id=self.user.id,
                            metered_id=self.metered_id,
                            stripe_payment_intent_id=intent.id,
                            units=refill.units,
                            amount=refill.amount,
                            currency=refill.currency,
                        )
                    ]
                )
            elif intent.status in (
                "requires_payment_method",
                "requires_action",
                "canceled",
            ):
                refill.failed = refill.enabled
                refill.payment_method_id = None
            else:
                return
            refill.pending_intent_id = None
            await self.db.update([refill])


def _refill_payment_method(
    session: stripe.checkout.Session, session_id: str, user: models.UserBillingMixin
) -> str:
    """Return the saved payment method only after verifying card setup.

    1. Match the retrieved session to the webhook ID and require a completed
       setup. Buying a pack does not authorize future charges.
    2. Check the session's customer and user reference. The expanded
       SetupIntent must also belong to that customer.
    3. Require a successful off-session authorization and a payment method
       ID before enabling refills. Activation can trigger an immediate
       charge if the balance is already below the threshold.

    The customer may disable refills while Stripe responds. The caller
    rechecks the setup ID under the row lock before saving the method.
    """
    if (
        session.id != session_id
        or session.mode != "setup"
        or session.status != "complete"
    ):
        raise ValueError("Invalid auto-refill checkout session")
    if (
        session.customer != user.stripe_customer_id
        or session.client_reference_id != str(user.id)
    ):
        raise ValueError("Invalid auto-refill checkout account")

    setup = session.setup_intent
    if (
        not isinstance(setup, stripe.SetupIntent)
        or setup.customer != user.stripe_customer_id
    ):
        raise ValueError("Invalid auto-refill setup intent")
    if setup.status != "succeeded" or setup.usage != "off_session":
        raise ValueError("Invalid auto-refill authorization")
    if not isinstance(setup.payment_method, str):
        raise ValueError("Invalid auto-refill payment method")
    return setup.payment_method


async def handle_refill_event(
    event: stripe.Event,
    config: BillingConfig,
    db: DBConnection,
) -> None:
    """Route a signed webhook to the refill it can still affect.

    1. Look up the outstanding setup or payment by its Stripe ID. Manual
       purchases also emit checkout.session.completed. An unrelated event
       or a retry for a settled payment has no matching refill to update.
    2. For a payment, settle against the pending intent under a lock. For
       a setup, retrieve the expanded SetupIntent to verify card consent.
    3. Recheck the setup ID under the lock. Disabling refills or starting a
       new setup while Stripe responds invalidates the old authorization.
       Only then save the card and check whether a refill is already due.
    """
    table = config.BILLING_MODELS.AUTO_REFILL
    if table is None:
        return
    if event.type == "checkout.session.completed":
        reference = table.setup_session_id
    elif event.type in (
        "payment_intent.succeeded",
        "payment_intent.payment_failed",
        "payment_intent.canceled",
    ):
        reference = table.pending_intent_id
    else:
        return
    object_id = event.data.object.id
    rows = await db.exec(select(table).where(reference == object_id))
    if not rows:
        return
    refill = rows[0]
    user = await db.get(config.BILLING_MODELS.USER, refill.user_id)
    if not user or not user.stripe_customer_id:
        raise ValueError("Unknown refill customer")
    account = Prepaid(config, db, user, refill.metered_id)
    if event.type != "checkout.session.completed":
        if not isinstance(event.data.object, stripe.PaymentIntent):
            raise ValueError("Expected a payment intent")
        await account._settle(event.data.object)
        return
    session = await stripe.checkout.Session.retrieve_async(
        object_id,
        expand=["setup_intent"],
        api_key=config.STRIPE_API_KEY,
    )
    payment_method = _refill_payment_method(session, object_id, user)
    async with db.transaction():
        current = await account.refill_status(lock=True)
        if not current or current.setup_session_id != session.id or current.failed:
            return
        if not current.enabled:
            current.payment_method_id = payment_method
            await db.update([current])
    await account.check_refill()
