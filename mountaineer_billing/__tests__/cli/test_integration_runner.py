from __future__ import annotations

import asyncio
import importlib
import sys
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import stripe
from click.testing import CliRunner
from iceaxe import DBConnection
from iceaxe.base import DBModelMetaclass

from mountaineer.config import register_config_in_context, unregister_config

from mountaineer_billing.__tests__ import conf_models as models
from mountaineer_billing.__tests__.cli.catalog import advertised_catalog
from mountaineer_billing.__tests__.daemons.payloads import build_paid_session
from mountaineer_billing.__tests__.stripe_events import (
    URL,
    event_body,
    signature,
    webhook_client,
)
from mountaineer_billing.dependencies.metered import new_database_session
from mountaineer_billing.enums import SyncStatus

RUNNER_PROJECT_ROOT = Path(__file__).resolve().parents[3] / "integration-runner"
if str(RUNNER_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(RUNNER_PROJECT_ROOT))


@pytest.fixture(autouse=True)
def clear_registered_config() -> Iterator[None]:
    unregister_config()
    try:
        yield
    finally:
        DBModelMetaclass._registry = [
            model
            for model in DBModelMetaclass._registry
            if not getattr(model, "__module__", "").startswith("integration_runner.")
        ]
        DBModelMetaclass._cached_args = {
            model: args
            for model, args in DBModelMetaclass._cached_args.items()
            if not getattr(model, "__module__", "").startswith("integration_runner.")
        }
        unregister_config()


@pytest.mark.asyncio
async def test_runner_projects_a_signed_one_time_checkout(
    config: models.AppConfig, db_connection: DBConnection, tmp_path: Path
) -> None:
    cli = importlib.import_module("integration_runner.cli")
    runner = cli.IntegrationRunnerConfig(
        POSTGRES_HOST=config.POSTGRES_HOST,
        POSTGRES_PORT=config.POSTGRES_PORT,
        POSTGRES_USER=config.POSTGRES_USER,
        POSTGRES_PASSWORD=config.POSTGRES_PASSWORD,
        POSTGRES_DB=config.POSTGRES_DB,
        STRIPE_API_KEY="sk_test_example",
        STRIPE_WEBHOOK_SECRET="secret",
        INTEGRATION_RUNNER_PRODUCT_ID="ONEOFF_50_ITEMS",
        INTEGRATION_RUNNER_VIDEO_DIR=tmp_path,
        INTEGRATION_RUNNER_POST_CHECKOUT_TIMEOUT_MS=1000,
    )
    # The runner resets only its own tables in the disposable test database.
    await db_connection.conn.execute("CREATE TABLE runner_sentinel (id int)")
    recorded_video = tmp_path / "video.webm"

    async def pay(**kwargs: object) -> object:
        assert kwargs["checkout_url"] == "https://example.com/checkout"
        assert kwargs["video_dir"] == tmp_path
        [created] = create_session.await_args_list
        request = created.kwargs
        assert request["mode"] == "payment"
        assert request["customer"] == "cus_test"
        assert request["line_items"] == [{"price": "price_pack", "quantity": 1}]
        paid = build_paid_session(customer_id="cus_test")
        paid.update(
            client_reference_id=request["client_reference_id"],
            metadata=request["metadata"],
        )
        body = event_body("evt_runner", "checkout.session.completed", paid)
        async with new_database_session(runner) as db, webhook_client(db) as client:
            response = await client.post(URL, content=body, headers=signature(body))
            assert response.status_code == 200, response.text
        return cli.BrowserRunResult(
            final_url=runner.INTEGRATION_RUNNER_SUCCESS_URL, video_path=recorded_video
        )

    products, prices = advertised_catalog()
    with (
        register_config_in_context(runner),
        patch("stripe.Product.list") as list_products,
        patch("stripe.Price.list") as list_prices,
        patch(
            "stripe.Customer.create_async",
            return_value=stripe.Customer.construct_from({"id": "cus_test"}, None),
        ),
        patch(
            "stripe.checkout.Session.create_async",
            return_value=stripe.checkout.Session.construct_from(
                {"id": "cs_test", "url": "https://example.com/checkout"}, None
            ),
        ) as create_session,
        patch.object(cli, "run_checkout_browser", side_effect=pay),
    ):
        list_products.return_value.auto_paging_iter.return_value = products
        list_prices.return_value.auto_paging_iter.return_value = [
            dict(p, id=price_id)
            for p, price_id in zip(prices, ("price_gold", "price_pack"), strict=True)
        ]
        result = await asyncio.to_thread(CliRunner().invoke, cli.main, [])

    assert result.exit_code == 0, result.exception
    assert "Checkout URL: https://example.com/checkout" in result.output
    assert f"Final URL: {runner.INTEGRATION_RUNNER_SUCCESS_URL}" in result.output
    assert "Stripe Customer ID: cus_test" in result.output
    assert "Stripe Object Types: checkout.session" in result.output
    assert "Checkout Sessions: 1" in result.output
    assert "Subscriptions: 0" in result.output
    assert "Resource Access Rows: 1" in result.output
    assert "Payments: 1" in result.output
    assert "Projection Status: clean" in result.output
    assert f"Video: {recorded_video}" in result.output
    assert await db_connection.conn.fetchval(
        "SELECT to_regclass('runner_sentinel') IS NOT NULL"
    )


def test_integration_runner_command_rejects_unknown_product(
    config: models.AppConfig,
) -> None:
    main = importlib.import_module("integration_runner.cli").main

    runner_config = SimpleNamespace(
        BILLING_PRODUCTS=config.BILLING_PRODUCTS,
        INTEGRATION_RUNNER_PRODUCT_ID="DOES_NOT_EXIST",
        INTEGRATION_RUNNER_PRICE_ID=models.PriceID.DEFAULT,
    )

    with patch(
        "integration_runner.cli.get_runner_config",
        return_value=runner_config,
    ):
        result = CliRunner().invoke(main, [])

    assert result.exit_code != 0
    assert "Unknown product id" in result.output


def test_integration_runner_config_requires_test_stripe_key() -> None:
    IntegrationRunnerConfig = importlib.import_module(
        "integration_runner.config"
    ).IntegrationRunnerConfig

    with pytest.raises(ValueError, match="sk_test_"):
        IntegrationRunnerConfig(STRIPE_API_KEY="sk_live_123")


def test_billing_state_errors_require_subscription_rows_for_recurring_checkout() -> (
    None
):
    cli_module = importlib.import_module("integration_runner.cli")

    state = cli_module.ObservedBillingState(
        stripe_customer_id="cus_test",
        stripe_object_count=2,
        stripe_object_types=("checkout.session", "customer"),
        clean_stripe_object_types=("checkout.session", "customer"),
        checkout_session_count=1,
        subscription_count=0,
        resource_access_count=1,
        payment_count=1,
        projection_statuses=(SyncStatus.CLEAN,),
    )

    errors = cli_module._billing_state_errors(
        state,
        expect_subscription=True,
    )

    assert "subscription is missing from clean StripeObject rows" in errors
    assert "no Subscription rows were projected" in errors


@pytest.mark.asyncio
async def test_wait_for_materialized_billing_state_retries_until_sync_is_clean() -> (
    None
):
    cli_module = importlib.import_module("integration_runner.cli")

    pending_state = cli_module.ObservedBillingState(
        stripe_customer_id="cus_test",
        stripe_object_count=1,
        stripe_object_types=("customer",),
        clean_stripe_object_types=("customer",),
        checkout_session_count=0,
        subscription_count=0,
        resource_access_count=0,
        payment_count=0,
        projection_statuses=(SyncStatus.PENDING,),
    )
    materialized_state = cli_module.ObservedBillingState(
        stripe_customer_id="cus_test",
        stripe_object_count=3,
        stripe_object_types=("checkout.session", "customer", "subscription"),
        clean_stripe_object_types=("checkout.session", "customer", "subscription"),
        checkout_session_count=1,
        subscription_count=1,
        resource_access_count=1,
        payment_count=1,
        projection_statuses=(SyncStatus.CLEAN,),
    )
    config = SimpleNamespace(
        INTEGRATION_RUNNER_POST_CHECKOUT_TIMEOUT_MS=1_000,
        INTEGRATION_RUNNER_POST_CHECKOUT_POLL_INTERVAL_MS=0,
    )

    with (
        patch(
            "integration_runner.cli._load_billing_state",
            new=AsyncMock(side_effect=[pending_state, materialized_state]),
        ) as mock_load_billing_state,
        patch(
            "integration_runner.cli.asyncio.sleep",
            new=AsyncMock(return_value=None),
        ) as mock_sleep,
    ):
        summary = await cli_module._wait_for_materialized_billing_state(
            config=config,
            db_connection=object(),
            user_id="user_test",
            expect_subscription=True,
        )

    assert summary == cli_module.MaterializedBillingSummary(
        stripe_customer_id="cus_test",
        stripe_object_count=3,
        stripe_object_types=("checkout.session", "customer", "subscription"),
        checkout_session_count=1,
        subscription_count=1,
        resource_access_count=1,
        payment_count=1,
        projection_status=SyncStatus.CLEAN,
    )
    assert mock_load_billing_state.await_count == 2
    mock_sleep.assert_awaited_once_with(0.0)
