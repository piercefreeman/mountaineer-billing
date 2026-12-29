from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Literal, Protocol
from uuid import UUID

import stripe
from fastapi import Depends
from iceaxe import DBConnection, select
from iceaxe.mountaineer import DatabaseDependencies

from mountaineer.dependencies import CoreDependencies
from mountaineer_auth import AuthDependencies, UserAuthMixin

from mountaineer_billing import models
from mountaineer_billing.config import BillingConfig
from mountaineer_billing.enums import PriceBillingInterval, StripeStatus
from mountaineer_billing.products import (
    Price,
    PriceIDBase,
    ProductIDBase,
)

if TYPE_CHECKING:
    from stripe.params.checkout import SessionCreateParams


INTERNAL_USER_ID_KEY = "internal_user_id"
PREPAID_TERMS_KEY = "mountaineer_prepaid"


async def stripe_customer_id_for_user(
    user: UserAuthMixin = Depends(AuthDependencies.require_valid_user),
    config: BillingConfig = Depends(
        CoreDependencies.get_config_with_type(BillingConfig)
    ),
    db_connection: DBConnection = Depends(DatabaseDependencies.get_db_connection),
) -> str:
    """
    Inspect the current client user session. Determine if they already have a stripe
    Customer object. If not create a new one.

    """
    if not isinstance(user, models.UserBillingMixin):
        raise ValueError(
            f"User model {user} is not a subclass of models.UserBillingMixin"
        )

    if user.stripe_customer_id:
        return user.stripe_customer_id

    # A concurrent first checkout may have linked this account while we waited.
    async with db_connection.transaction(ensure=True):
        table = config.BILLING_MODELS.USER
        [account] = await db_connection.exec(
            select(table).where(table.id == user.id).for_update()
        )
        if not account.stripe_customer_id:
            customer = await stripe.Customer.create_async(
                name=account.full_name or "Guest Customer",
                email=user.email,
                metadata={INTERNAL_USER_ID_KEY: str(user.id)},
                api_key=config.STRIPE_API_KEY,
                idempotency_key=f"billing-customer-{user.id}",
            )
            account.stripe_customer_id = customer.id
            await db_connection.update([account])
        user.stripe_customer_id = account.stripe_customer_id
        return account.stripe_customer_id


def customer_session_authorization(
    enabled_components: Sequence[Literal["buy_button", "pricing_table"]],
) -> Callable[[str, BillingConfig], str]:
    """
    Create a customer session that is correctly provisioned to be used. Expires
    in 30 minutes. Use like:

    ```python
    async def render(
        self,
        user_billing_authorization: str = Depends(
            BillingDependencies.customer_session_authorization(
                ["pricing_table"]
            )
        )
    ):
        # Pass the user authorization to your pricing table
        ...

    ```

    Supported components are listed at https://docs.stripe.com/api/customer_sessions/create

    """

    def dependency(
        stripe_customer_id: str = Depends(stripe_customer_id_for_user),
        config: BillingConfig = Depends(
            CoreDependencies.get_config_with_type(BillingConfig)
        ),
    ) -> str:
        customer_session = stripe.CustomerSession.create(
            customer=stripe_customer_id,
            # Enabled components always follow the same syntax
            components={
                enabled_component: {"enabled": True}
                for enabled_component in enabled_components
            },
            api_key=config.STRIPE_API_KEY,
        )
        return customer_session.client_secret

    return dependency


class CheckoutBuilder(Protocol):
    """Create a hosted Checkout URL for a signed-in customer."""

    async def __call__(
        self,
        *,
        products: Sequence[tuple[ProductIDBase, PriceIDBase]],
        success_url: str,
        cancel_url: str,
        allow_promotion_codes: bool = False,
        operation_id: UUID | None = None,
    ) -> str: ...


async def stripe_price_id_for_product(
    db: DBConnection, config: BillingConfig, product_id: ProductIDBase, price: Price
) -> str:
    table = config.BILLING_MODELS.PRODUCT_PRICE
    prices = await db.exec(
        select(table).where(
            table.product_id == product_id,
            table.price_id == price.id,
            table.frequency == price.frequency,
        )
    )
    if len(prices) != 1:
        raise ValueError(f"Expected one synced price for {product_id} and {price.id}")
    return prices[0].stripe_price_id


async def create_checkout_session(
    config: BillingConfig,
    user: models.UserBillingMixin,
    stripe_customer_id: str,
    *,
    stripe_price_ids: Sequence[str],
    mode: Literal["payment", "subscription"],
    success_url: str,
    cancel_url: str,
    operation_id: UUID | None,
    allow_promotion_codes: bool = False,
    prepaid_terms: models.PrepaidTerms | None = None,
) -> stripe.checkout.Session:
    metadata = {INTERNAL_USER_ID_KEY: str(user.id)}
    checkout_kwargs: SessionCreateParams = {
        "customer": stripe_customer_id,
        "client_reference_id": str(user.id),
        "line_items": [
            {"price": price_id, "quantity": 1} for price_id in stripe_price_ids
        ],
        "mode": mode,
        "success_url": success_url,
        "cancel_url": cancel_url,
        "allow_promotion_codes": allow_promotion_codes,
        "metadata": metadata,
        "api_key": config.STRIPE_API_KEY,
    }
    if prepaid_terms is not None:
        checkout_kwargs["metadata"] = {
            **metadata,
            PREPAID_TERMS_KEY: prepaid_terms.model_dump_json(),
        }
    if operation_id is not None:
        checkout_kwargs["idempotency_key"] = f"checkout-{user.id}-{operation_id}"
    if mode == "payment":
        checkout_kwargs["payment_intent_data"] = {"metadata": metadata}
    else:
        checkout_kwargs["subscription_data"] = {"metadata": metadata}

    return await stripe.checkout.Session.create_async(**checkout_kwargs)


def checkout_builder(
    db_connection: DBConnection = Depends(DatabaseDependencies.get_db_connection),
    config: BillingConfig = Depends(
        CoreDependencies.get_config_with_type(BillingConfig)
    ),
    stripe_customer_id: str = Depends(stripe_customer_id_for_user),
    user: models.UserBillingMixin = Depends(AuthDependencies.require_valid_user),
) -> CheckoutBuilder:
    """Build one-time or recurring Checkout sessions for the current user.

    Pass the same operation_id and parameters for retries of a single purchase.
    """

    async def build_checkout(
        *,
        products: Sequence[tuple[ProductIDBase, PriceIDBase]],
        success_url: str,
        cancel_url: str,
        allow_promotion_codes: bool = False,
        operation_id: UUID | None = None,
    ) -> str:
        stripe_price_ids: list[str] = []

        ids_to_products = {
            (product.id, price.id): (product, price)
            for product in config.BILLING_PRODUCTS
            for price in product.prices
        }

        billing_intervals: set[PriceBillingInterval] = set()

        for product_id, price_id in products:
            if (product_id, price_id) not in ids_to_products:
                raise ValueError(
                    f"Product {product_id} and price {price_id} are not defined in the billing configuration"
                )

            product, price = ids_to_products[(product_id, price_id)]

            stripe_price_ids.append(
                await stripe_price_id_for_product(
                    db_connection, config, product.id, price
                )
            )
            billing_intervals.add(price.frequency)

        if PriceBillingInterval.ONETIME in billing_intervals:
            # Stripe constrains checkout sessions to either be "payment" for one-off purchases
            # or "subscription" to manage longer-term billing
            if len(billing_intervals) > 1:
                raise ValueError(
                    "Checkout sessions can only be started for one-time payments, or subscriptions."
                )

        checkout_session = await create_checkout_session(
            config,
            user,
            stripe_customer_id,
            stripe_price_ids=stripe_price_ids,
            mode="payment"
            if billing_intervals == {PriceBillingInterval.ONETIME}
            else "subscription",
            success_url=success_url,
            cancel_url=cancel_url,
            allow_promotion_codes=allow_promotion_codes,
            operation_id=operation_id,
        )
        if not checkout_session.url:
            raise ValueError("Missing Stripe Checkout URL")
        return checkout_session.url

    return build_checkout


async def any_subscription(
    config: BillingConfig = Depends(
        CoreDependencies.get_config_with_type(BillingConfig)
    ),
    db_connection: DBConnection = Depends(DatabaseDependencies.get_db_connection),
    user: models.UserBillingMixin = Depends(AuthDependencies.require_valid_user),
) -> models.Subscription | None:
    """
    Returns a "valid" subscription object for the user, if any. This subscription object just
    represents the current state of the user's subscription, and is not necessarily the one
    that is active.

    If the user has *any* subscription in the database (even an expired one), we typically want
    to show them the subscription setting page to allow them to restart an existing subscription
    The exception here are cancelled subscriptions, which can't be reset and are effectively
    discarded from the system.

    https://docs.stripe.com/billing/subscriptions/cancel

    """
    subscription_query = select(config.BILLING_MODELS.SUBSCRIPTION).where(
        config.BILLING_MODELS.SUBSCRIPTION.user_id == user.id,
        config.BILLING_MODELS.SUBSCRIPTION.stripe_status != StripeStatus.CANCELED,
    )
    subscriptions = await db_connection.exec(subscription_query)
    return subscriptions[0] if subscriptions else None


async def edit_checkout_link(
    config: BillingConfig = Depends(
        CoreDependencies.get_config_with_type(BillingConfig)
    ),
    user: models.UserBillingMixin = Depends(AuthDependencies.require_valid_user),
) -> str:
    if not user.stripe_customer_id:
        raise ValueError("No stripe_customer_id linked to the current user")

    session = stripe.billing_portal.Session.create(
        customer=user.stripe_customer_id,
        api_key=config.STRIPE_API_KEY,
        # TODO: Implement the return url
        # return_url=request.redirect_url,
    )
    return session.url
