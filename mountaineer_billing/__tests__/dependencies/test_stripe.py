import asyncio
from unittest.mock import Mock, patch
from urllib.parse import parse_qs
from uuid import UUID, uuid4

import pytest
import stripe
from fastapi import Request
from iceaxe import DBConnection
from iceaxe.mountaineer import DatabaseDependencies

from mountaineer.dependencies import get_function_dependencies

from mountaineer_billing import dependencies as BillingDependencies
from mountaineer_billing.__tests__ import conf_models as models
from mountaineer_billing.__tests__.concurrency import wait_for_blocked_writer
from mountaineer_billing.dependencies.metered import new_database_session
from mountaineer_billing.dependencies.stripe import INTERNAL_USER_ID_KEY
from mountaineer_billing.enums import PriceBillingInterval, StripeStatus


@pytest.mark.asyncio
async def test_checkout_builder(
    user: models.User,
    mock_request: Request,
    config: models.AppConfig,
    db_connection: DBConnection,
) -> None:
    # Make sure our prices have equivalent database objects with a stripe-id assigned
    product_price = models.ProductPrice(
        stripe_price_id="test_price_1",
        product_id=models.ProductID.ONEOFF_50_ITEMS,
        frequency=PriceBillingInterval.ONETIME,
        price_id=models.PriceID.DEFAULT,
    )
    await db_connection.insert([product_price])

    with (
        patch("stripe.Customer.create_async") as mocked_customer,
        patch("stripe.checkout.Session.create_async") as mocked_session,
    ):
        mocked_customer.return_value = stripe.Customer.construct_from(
            {
                "id": "cus_PcG7pNgMcOVbra",
            },
            key="TEST_KEY",
        )
        mocked_session.return_value = stripe.checkout.Session.construct_from(
            {
                "url": "TEST_URL",
            },
            key="TEST_KEY",
        )

        async with get_function_dependencies(
            callable=BillingDependencies.checkout_builder,
            request=mock_request,
            dependency_overrides={
                DatabaseDependencies.get_db_connection: lambda: db_connection,
            },
        ) as values:
            build_checkout = BillingDependencies.checkout_builder(**values)

        checkout_url = await build_checkout(
            products=[
                (models.ProductID.ONEOFF_50_ITEMS, models.PriceID.DEFAULT),
            ],
            success_url="http://localhost:8000/success",
            cancel_url="http://localhost:8000/cancel",
        )
        assert checkout_url == "TEST_URL"
        mocked_customer.assert_awaited_once_with(
            idempotency_key=f"billing-customer-{user.id}",
            name="Guest Customer",
            email=user.email,
            metadata={INTERNAL_USER_ID_KEY: str(user.id)},
            api_key=config.STRIPE_API_KEY,
        )
        mocked_session.assert_awaited_once()
        session_kwargs = mocked_session.call_args.kwargs
        assert session_kwargs["client_reference_id"] == str(user.id)
        assert session_kwargs["metadata"] == {INTERNAL_USER_ID_KEY: str(user.id)}
        assert session_kwargs["payment_intent_data"] == {
            "metadata": {INTERNAL_USER_ID_KEY: str(user.id)}
        }

        mocked_session.return_value.url = None
        with pytest.raises(ValueError, match="Missing Stripe Checkout URL"):
            await build_checkout(
                products=((models.ProductID.ONEOFF_50_ITEMS, models.PriceID.DEFAULT),),
                success_url="http://localhost:8000/success",
                cancel_url="http://localhost:8000/cancel",
            )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stripe_status, expected_subscription",
    [
        (StripeStatus.ACTIVE, True),
        (StripeStatus.TRIALING, True),
        (StripeStatus.UNPAID, True),
        (StripeStatus.CANCELED, False),
    ],
)
async def test_any_subscription(
    stripe_status: StripeStatus,
    expected_subscription: bool,
    config: models.AppConfig,
    user: models.User,
    other_user: models.User,
    db_connection: DBConnection,
) -> None:
    await db_connection.insert(
        [
            models.Subscription(
                stripe_subscription_id=sub_id,
                stripe_current_period_start=None,
                stripe_current_period_end=None,
                stripe_status=status,
                user_id=owner.id,
            )
            for owner, sub_id, status in [
                (other_user, "sub_other", StripeStatus.ACTIVE),
                (user, "sub_mine", stripe_status),
            ]
        ]
    )
    found = await BillingDependencies.any_subscription(config, db_connection, user)
    assert (found.stripe_subscription_id if found else None) == (
        "sub_mine" if expected_subscription else None
    )


@pytest.mark.asyncio
async def test_concurrent_first_checkouts_share_a_customer(
    config: models.AppConfig,
    user: models.User,
    db_connection: DBConnection,
) -> None:
    lookup = BillingDependencies.stripe_customer_id_for_user
    with patch("stripe.Customer.create_async") as create:
        create.return_value = stripe.Customer.construct_from({"id": "cus_first"}, None)
        async with new_database_session(config) as other, asyncio.TaskGroup() as tasks:
            async with db_connection.transaction():
                assert (
                    await lookup(user.model_copy(), config, db_connection)
                    == "cus_first"
                )
                retry = tasks.create_task(lookup(user.model_copy(), config, other))
                await wait_for_blocked_writer(db_connection, other)
        assert retry.result() == "cus_first"
        create.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "product, frequency, mode",
    [
        (
            models.ProductID.SUBSCRIPTION_GOLD,
            PriceBillingInterval.MONTH,
            "subscription",
        ),
        (models.ProductID.ONEOFF_50_ITEMS, PriceBillingInterval.ONETIME, "payment"),
    ],
)
async def test_checkout_retries_share_a_purchase_key(
    config: models.AppConfig,
    user: models.User,
    db_connection: DBConnection,
    product: models.ProductID,
    frequency: PriceBillingInterval,
    mode: str,
) -> None:
    config = config.model_copy(update={"STRIPE_API_KEY": "sk_test_example"})
    price = models.PriceID.DEFAULT
    await db_connection.insert(
        [
            models.ProductPrice(
                product_id=product,
                price_id=price,
                frequency=frequency,
                stripe_price_id="price_test",
            )
        ]
    )

    async def checkout(operation_id: UUID) -> str:
        async with new_database_session(config) as db:
            build = BillingDependencies.checkout_builder(db, config, "cus_1", user)
            return await build(
                products=[(product, price)],
                success_url="https://example.com/success",
                cancel_url="https://example.com/cancel",
                operation_id=operation_id,
            )

    purchase = uuid4()
    # Let the SDK build the outgoing requests, including the idempotency header.
    http = Mock(spec=stripe.HTTPClient)
    http.name = "test"
    http.request_with_retries_async.return_value = (
        '{"object":"checkout.session","id":"cs_test","url":"https://example.com"}',
        200,
        {},
    )
    with patch.object(stripe, "default_http_client", http):
        await asyncio.gather(checkout(purchase), checkout(purchase))
        await checkout(uuid4())
    first, retry, separate = http.request_with_retries_async.call_args_list
    assert first.args[3] == retry.args[3]
    assert parse_qs(first.args[3])["mode"] == [mode]
    key = first.args[2]["Idempotency-Key"]
    assert key == f"checkout-{user.id}-{purchase}"
    assert retry.args[2]["Idempotency-Key"] == key
    assert separate.args[2]["Idempotency-Key"] != key


@pytest.mark.asyncio
async def test_empty_checkout_is_rejected_before_creating_a_session(
    config: models.AppConfig,
    user: models.User,
    db_connection: DBConnection,
) -> None:
    build = BillingDependencies.checkout_builder(db_connection, config, "cus_1", user)
    with patch("stripe.checkout.Session.create_async") as create:
        with pytest.raises(ValueError, match="at least one product"):
            await build(
                products=[], success_url="https://ok", cancel_url="https://cancel"
            )
        create.assert_not_awaited()


@pytest.mark.asyncio
async def test_customer_session_and_portal_use_linked_account(
    config: models.AppConfig, user: models.User, db_connection: DBConnection
) -> None:
    with (
        patch("stripe.billing_portal.Session.create") as portal,
        patch("stripe.CustomerSession.create") as session,
    ):
        with pytest.raises(ValueError, match="No stripe_customer_id"):
            await BillingDependencies.edit_checkout_link(config, user)
        portal.assert_not_called()

        user.stripe_customer_id = "cus_existing"
        customer = await BillingDependencies.stripe_customer_id_for_user(
            user, config, db_connection
        )
        authorize = BillingDependencies.customer_session_authorization(
            ["pricing_table"]
        )
        session.return_value.client_secret = "session_secret"
        assert authorize(customer, config) == "session_secret"
        session.assert_called_once_with(
            customer="cus_existing",
            components={"pricing_table": {"enabled": True}},
            api_key=config.STRIPE_API_KEY,
        )
        portal.return_value.url = "https://example.com/portal"
        assert (
            await BillingDependencies.edit_checkout_link(config, user)
            == portal.return_value.url
        )
        portal.assert_called_once_with(
            customer="cus_existing", api_key=config.STRIPE_API_KEY
        )


@pytest.mark.asyncio
async def test_checkout_cannot_mix_one_time_and_subscription_prices(
    config: models.AppConfig, user: models.User, db_connection: DBConnection
) -> None:
    products = [(product.id, product.prices[0]) for product in models.BILLING_PRODUCTS]
    await db_connection.insert(
        [
            config.BILLING_MODELS.PRODUCT_PRICE(
                product_id=product,
                price_id=price.id,
                frequency=price.frequency,
                stripe_price_id=f"price_{product}",
            )
            for product, price in products
        ]
    )
    build = BillingDependencies.checkout_builder(db_connection, config, "cus_1", user)
    with patch("stripe.checkout.Session.create_async") as create:
        with pytest.raises(ValueError, match="one-time payments"):
            await build(
                products=[(product, price.id) for product, price in products],
                success_url="https://ok",
                cancel_url="https://cancel",
            )
        create.assert_not_awaited()


@pytest.mark.asyncio
async def test_auth_only_user_cannot_create_customer(
    config: models.AppConfig, db_connection: DBConnection
) -> None:
    from mountaineer_auth import UserAuthMixin

    user = UserAuthMixin(email="auth@example.com", hashed_password="test")
    with pytest.raises(ValueError, match="UserBillingMixin"):
        await BillingDependencies.stripe_customer_id_for_user(
            user, config, db_connection
        )
