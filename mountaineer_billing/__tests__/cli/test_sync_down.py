from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
from io import StringIO
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
import stripe
from click.testing import CliRunner
from iceaxe import DBConnection, select
from rich.console import Console

from mountaineer_billing.__tests__ import conf_models as models
from mountaineer_billing.cli.main import billing_sync
from mountaineer_billing.cli.sync_down import StripeSyncDown
from mountaineer_billing.cli.sync_down_reporter import RichSyncDownReporter
from mountaineer_billing.cli.sync_up import (
    INTERNAL_FREQUENCY_KEY,
    INTERNAL_PRICE_ID_KEY,
    INTERNAL_PRODUCT_ID_KEY,
)
from mountaineer_billing.dependencies.stripe import stripe_price_id_for_product
from mountaineer_billing.enums import PriceBillingInterval, SyncStatus


class FakeListResponse:
    def __init__(self, objects: list[object]) -> None:
        self._objects = objects

    def auto_paging_iter(self) -> Iterator[object]:
        return iter(self._objects)


def build_customer(*, customer_id: str = "cus_test") -> stripe.Customer:
    return stripe.Customer.construct_from(
        {
            "object": "customer",
            "id": customer_id,
            "created": 1,
            "livemode": False,
        },
        key="test_stripe_key",
    )


def build_price(*, stripe_price_id: str = "price_test") -> stripe.Price:
    return stripe.Price.construct_from(
        {
            "object": "price",
            "id": stripe_price_id,
            "active": True,
            "billing_scheme": "per_unit",
            "created": 1,
            "currency": "usd",
            "livemode": False,
            "metadata": {
                INTERNAL_PRODUCT_ID_KEY: str(models.ProductID.SUBSCRIPTION_GOLD),
                INTERNAL_PRICE_ID_KEY: str(models.PriceID.DEFAULT),
                INTERNAL_FREQUENCY_KEY: PriceBillingInterval.MONTH.value,
            },
            "product": "prod_test",
            "type": "recurring",
            "unit_amount": 2999,
            "recurring": {
                "interval": "month",
                "interval_count": 1,
                "usage_type": "licensed",
            },
        },
        key="test_stripe_key",
    )


def build_product() -> stripe.Product:
    return stripe.Product.construct_from(
        {
            "object": "product",
            "id": "prod_test",
            "active": True,
            "created": 1,
            "images": [],
            "livemode": False,
            "marketing_features": [],
            "metadata": {},
            "name": "Test Product",
            "updated": 2,
        },
        key="test_stripe_key",
    )


def build_subscription() -> stripe.Subscription:
    return stripe.Subscription.construct_from(
        {
            "object": "subscription",
            "id": "sub_test",
            "automatic_tax": {"enabled": False},
            "billing_cycle_anchor": 1,
            "billing_mode": {"type": "flexible"},
            "cancel_at_period_end": False,
            "collection_method": "charge_automatically",
            "created": 1,
            "currency": "usd",
            "customer": "cus_test",
            "discounts": [],
            "invoice_settings": {"issuer": {"type": "self"}},
            "items": {
                "object": "list",
                "data": [],
                "has_more": False,
                "url": "/v1/subscription_items?subscription=sub_test",
            },
            "livemode": False,
            "metadata": {},
            "start_date": 1,
            "status": "active",
        },
        key="test_stripe_key",
    )


@pytest.mark.asyncio
async def test_sync_down_persists_supported_objects_and_price_mappings(
    config: models.AppConfig,
    db_connection: DBConnection,
) -> None:
    with (
        patch("stripe.Charge.list", return_value=FakeListResponse([])),
        patch(
            "stripe.checkout.Session.list",
            return_value=FakeListResponse([]),
        ),
        patch(
            "stripe.Customer.list", return_value=FakeListResponse([build_customer()])
        ),
        patch("stripe.Invoice.list", return_value=FakeListResponse([])),
        patch("stripe.PaymentIntent.list", return_value=FakeListResponse([])),
        patch(
            "stripe.Price.list",
            side_effect=[
                FakeListResponse([build_price()]),
                FakeListResponse([]),
            ],
        ),
        patch("stripe.Product.list", return_value=FakeListResponse([build_product()])),
        patch(
            "stripe.Subscription.list",
            return_value=FakeListResponse([build_subscription()]),
        ),
        patch(
            "mountaineer_billing.cli.sync_down.MaterializeSubscriptions.run",
            new=AsyncMock(return_value=None),
        ) as mock_materialize,
    ):
        summary = await StripeSyncDown(config=config).sync_objects(db_connection)

    assert summary.synced_counts["customer"] == 1
    assert summary.synced_counts["price"] == 1
    assert summary.synced_counts["product"] == 1
    assert summary.synced_counts["subscription"] == 1
    assert summary.price_mappings_upserted == 1
    assert summary.customers_enqueued == 1
    mock_materialize.assert_awaited_once_with(
        stripe_customer_id="cus_test",
        _blocking=False,
    )

    stripe_objects = await db_connection.exec(select(models.StripeObject))
    assert len(stripe_objects) == 4
    assert {stripe_object.object_type for stripe_object in stripe_objects} == {
        "customer",
        "price",
        "product",
        "subscription",
    }

    product_prices = await db_connection.exec(select(models.ProductPrice))
    assert len(product_prices) == 1
    assert product_prices[0].stripe_price_id == "price_test"


@pytest.mark.asyncio
async def test_sync_down_updates_existing_rows_without_duplicates(
    config: models.AppConfig,
    db_connection: DBConnection,
) -> None:
    await db_connection.insert(
        [
            models.StripeObject(
                stripe_id="prod_test",
                object_type="product",
                generic_payload={"stale": True},
                sync_status=SyncStatus.PENDING,
            ),
            models.ProductPrice(
                product_id=models.ProductID.SUBSCRIPTION_GOLD,
                price_id=models.PriceID.DEFAULT,
                frequency=PriceBillingInterval.MONTH,
                stripe_price_id="price_old",
            ),
        ]
    )

    with (
        patch("stripe.Charge.list", return_value=FakeListResponse([])),
        patch(
            "stripe.checkout.Session.list",
            return_value=FakeListResponse([]),
        ),
        patch("stripe.Customer.list", return_value=FakeListResponse([])),
        patch("stripe.Invoice.list", return_value=FakeListResponse([])),
        patch("stripe.PaymentIntent.list", return_value=FakeListResponse([])),
        patch(
            "stripe.Price.list",
            side_effect=[
                FakeListResponse([build_price()]),
                FakeListResponse([]),
            ],
        ),
        patch("stripe.Product.list", return_value=FakeListResponse([build_product()])),
        patch("stripe.Subscription.list", return_value=FakeListResponse([])),
        patch(
            "mountaineer_billing.cli.sync_down.MaterializeSubscriptions.run",
            new=AsyncMock(return_value=None),
        ),
    ):
        await StripeSyncDown(config=config).sync_objects(db_connection)

    saved_products = await db_connection.exec(
        select(models.StripeObject).where(models.StripeObject.stripe_id == "prod_test")
    )
    assert len(saved_products) == 1
    assert saved_products[0].sync_status == SyncStatus.CLEAN
    assert saved_products[0].product is not None
    assert saved_products[0].product["name"] == "Test Product"

    product_prices = await db_connection.exec(
        select(models.ProductPrice).where(
            models.ProductPrice.product_id == models.ProductID.SUBSCRIPTION_GOLD,
            models.ProductPrice.price_id == models.PriceID.DEFAULT,
        )
    )
    assert {p.stripe_price_id for p in product_prices} == {"price_old", "price_test"}
    assert (
        await stripe_price_id_for_product(
            db_connection,
            config,
            models.ProductID.SUBSCRIPTION_GOLD,
            config.BILLING_PRODUCTS[0].prices[0],
        )
        == "price_test"
    )


@pytest.mark.asyncio
async def test_sync_down_logs_progress_with_throughput_only(
    config: models.AppConfig,
    db_connection: DBConnection,
) -> None:
    sync_down = StripeSyncDown(config=config)
    sync_down.progress_log_interval_objects = 2
    sync_down.progress_log_interval_seconds = 3600

    with (
        patch("stripe.Charge.list", return_value=FakeListResponse([])),
        patch(
            "stripe.checkout.Session.list",
            return_value=FakeListResponse([]),
        ),
        patch(
            "stripe.Customer.list",
            return_value=FakeListResponse(
                [
                    build_customer(customer_id="cus_one"),
                    build_customer(customer_id="cus_two"),
                ]
            ),
        ),
        patch("stripe.Invoice.list", return_value=FakeListResponse([])),
        patch("stripe.PaymentIntent.list", return_value=FakeListResponse([])),
        patch(
            "stripe.Price.list",
            side_effect=[FakeListResponse([]), FakeListResponse([])],
        ),
        patch("stripe.Product.list", return_value=FakeListResponse([])),
        patch("stripe.Subscription.list", return_value=FakeListResponse([])),
        patch(
            "mountaineer_billing.cli.sync_down.MaterializeSubscriptions.run",
            new=AsyncMock(return_value="workflow-instance-id"),
        ),
        patch("mountaineer_billing.cli.sync_down_reporter.LOGGER.info") as mock_info,
    ):
        await sync_down.sync_objects(db_connection)

    rendered_messages = [
        call.args[0] % call.args[1:] if len(call.args) > 1 else call.args[0]
        for call in mock_info.call_args_list
    ]
    assert any(
        "Stripe customer sync progress: 2 objects synced" in message
        and "objects/sec" in message
        for message in rendered_messages
    )
    assert not any("ETA" in message for message in rendered_messages)


def test_sync_down_keeps_plain_progress_in_redirected_output() -> None:
    output = StringIO()
    console = Console(file=output, force_terminal=False, width=120)

    with RichSyncDownReporter(console=console) as reporter:
        reporter.start_sync(api_version="2026-03-25.dahlia")
        reporter.start_endpoint(object_type="charge")
        reporter.update_endpoint(
            object_type="charge",
            synced_count=500,
            elapsed_seconds=10.0,
            objects_per_second=50.0,
        )
        reporter.complete_endpoint(
            object_type="charge",
            synced_count=500,
            elapsed_seconds=10.0,
            objects_per_second=50.0,
        )
        reporter.queue_materialization(customer_count=3)
        reporter.complete_sync(
            elapsed_seconds=12.0,
            total_synced=500,
            price_mappings_upserted=2,
            customers_enqueued=3,
        )

    rendered = output.getvalue()
    assert rendered.splitlines() == [
        "Syncing Stripe  API 2026-03-25.dahlia",
        "  charge  500 synced · 50.0/s · 10s",
        "✓ charge  500 synced · 50.0/s · 10s",
        "Queueing workflows for 3 customers",
        "✓ Synced 500 objects in 12s · 2 price mappings · 3 workflows queued",
    ]


def test_terminal_tracks_one_active_step_and_keeps_completions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TERM", "xterm")
    output = StringIO()
    console = Console(
        file=output, force_terminal=True, force_interactive=True, color_system=None
    )
    with RichSyncDownReporter(console=console) as reporter:
        reporter.start_sync(api_version="test")
        reporter.start_endpoint(object_type="charge")
        reporter.update_endpoint(
            object_type="charge",
            synced_count=1250,
            elapsed_seconds=10,
            objects_per_second=125,
        )
        reporter.progress.refresh()
        assert "Syncing charge 1,250 synced · 125.0/s" in output.getvalue()
        reporter.complete_endpoint(
            object_type="charge",
            synced_count=1250,
            elapsed_seconds=10,
            objects_per_second=125,
        )
        reporter.start_endpoint(object_type="invoice")
        assert len(reporter.progress.tasks) == 1
        reporter.complete_endpoint(
            object_type="invoice",
            synced_count=0,
            elapsed_seconds=0,
            objects_per_second=0,
        )
        update = reporter.queue_materialization(customer_count=3)
        assert update is not None
        update(2)
        reporter.progress.refresh()
        assert "Queueing workflows 2/3" in output.getvalue()
        reporter.complete_sync(
            elapsed_seconds=12,
            total_synced=1250,
            price_mappings_upserted=0,
            customers_enqueued=3,
        )
    rendered = output.getvalue()
    assert rendered.count("✓ charge") == 1
    assert rendered.count("✓ invoice  0 synced") == 1
    assert "✓ Synced 1,250 objects" in rendered


def test_sync_down_reports_partial_results_without_rendering_warning_markup() -> None:
    output = StringIO()
    with RichSyncDownReporter(console=Console(file=output, width=120)) as reporter:
        reporter.warning("Skipping %s", "[red]cus_123[/red]")
        reporter.complete_sync(
            elapsed_seconds=60,
            total_synced=10,
            price_mappings_upserted=0,
            customers_enqueued=4,
        )
    assert "! Skipping [red]cus_123[/red]" in output.getvalue()
    assert "! Synced 10 objects in 1m00s" in output.getvalue()
    assert "4 workflows queued · 1 skipped" in output.getvalue()
    assert "✓" not in output.getvalue()


def test_sync_down_command_invokes_batch_driver_with_rich_reporter(
    config: models.AppConfig,
) -> None:
    fake_db_connection = object()
    batch_driver = Mock()
    batch_driver.sync_objects = AsyncMock(return_value=None)
    reporter_context = MagicMock()
    fake_reporter = Mock()
    fake_reporter.console.is_interactive = True
    reporter_context.__enter__.return_value = fake_reporter
    reporter_context.__exit__.return_value = None

    async def mock_run_with_db_connection(
        *, config: models.AppConfig, handler: Callable[[object], Awaitable[None]]
    ) -> None:
        return await handler(fake_db_connection)

    with (
        patch(
            "mountaineer_billing.cli.main.load_sync_config",
            return_value=config,
        ) as mock_load_config,
        patch(
            "mountaineer_billing.cli.main.run_with_db_connection",
            new=AsyncMock(side_effect=mock_run_with_db_connection),
        ) as mock_run_with_db,
        patch(
            "mountaineer_billing.cli.main.StripeSyncDown",
            return_value=batch_driver,
        ) as mock_batch_driver,
        patch(
            "mountaineer_billing.cli.main.RichSyncDownReporter",
            return_value=reporter_context,
        ) as mock_reporter_cls,
    ):
        result = CliRunner().invoke(
            billing_sync,
            ["down", "--config", "example.config:AppConfig"],
        )

    assert result.exit_code == 0
    mock_load_config.assert_called_once_with("example.config:AppConfig")
    mock_batch_driver.assert_called_once_with(config=config)
    batch_driver.sync_objects.assert_awaited_once_with(
        fake_db_connection,
        reporter=fake_reporter,
    )
    assert batch_driver.progress_log_interval_seconds == 0.25
    mock_reporter_cls.assert_called_once_with()
    mock_run_with_db.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "order", ["active_first", "active_last", "ambiguous", "archived_only", "missing"]
)
async def test_sync_down_selects_only_one_active_matching_offer(
    config: models.AppConfig,
    db_connection: DBConnection,
    monkeypatch: pytest.MonkeyPatch,
    order: str,
) -> None:
    from mountaineer_billing.cli import sync_down

    current = build_price(stripe_price_id="price_current")
    archived = build_price(stripe_price_id="price_archived")
    archived.active = False
    stale = build_price(stripe_price_id="price_stale")
    stale.unit_amount = 1999
    other_currency = build_price(stripe_price_id="price_eur")
    other_currency.currency = "eur"
    prices = [current, stale, other_currency, archived]
    if order == "active_last":
        prices.reverse()
    if order == "ambiguous":
        prices.append(build_price(stripe_price_id="price_other"))
    if order == "archived_only":
        prices.remove(current)
    endpoints = tuple(
        e for e in sync_down.SYNC_DOWN_ENDPOINTS if e.object_type == "price"
    )
    monkeypatch.setattr(sync_down, "SYNC_DOWN_ENDPOINTS", endpoints)
    with patch("stripe.Price.list", return_value=FakeListResponse([*prices])):
        for _ in range(2):
            await StripeSyncDown(config).sync_objects(db_connection)
    if order == "missing":
        with patch("stripe.Price.list", return_value=FakeListResponse([])):
            await StripeSyncDown(config).sync_objects(db_connection)
    product = config.BILLING_PRODUCTS[0]
    offer = stripe_price_id_for_product(
        db_connection, config, product.id, product.prices[0]
    )
    if order in {"ambiguous", "archived_only", "missing"}:
        with pytest.raises(ValueError, match="one synced price"):
            await offer
    else:
        assert await offer == "price_current"
    mappings = await db_connection.exec(select(models.ProductPrice))
    assert {p.stripe_price_id for p in mappings} == {p.id for p in prices}


@pytest.mark.parametrize(
    "metadata",
    [
        {},
        {INTERNAL_FREQUENCY_KEY: "quarter"},
        {INTERNAL_PRODUCT_ID_KEY: "unknown"},
    ],
)
def test_incomplete_or_unknown_price_metadata_is_not_mapped(
    config: models.AppConfig,
    metadata: dict[str, str],
) -> None:
    from mountaineer_billing.cli.sync_up import price_mapping_from_stripe_price
    from mountaineer_billing.stripe.types import StripePriceAdapter

    raw = build_price().to_dict()
    raw["metadata"] = {**raw["metadata"], **metadata} if metadata else {}
    price = StripePriceAdapter.validate_python(raw, api_version=stripe.api_version)
    assert price_mapping_from_stripe_price(config, price) is None


@pytest.mark.asyncio
async def test_single_price_sync_preserves_the_original_offer(
    config: models.AppConfig,
    db_connection: DBConnection,
) -> None:
    from mountaineer_billing.cli.sync_up import upsert_price_mapping_from_stripe_price
    from mountaineer_billing.stripe.types import StripePriceAdapter, StripePricePayload

    async def store(price: StripePricePayload) -> bool:
        return await upsert_price_mapping_from_stripe_price(
            config=config,
            db_connection=db_connection,
            remote_price=price,
        )

    assert not await store(None)
    raw = build_price().to_dict()
    raw.update(type="one_time", recurring=None, unit_amount=1999)
    raw["metadata"].update(
        internal_product_id="ONEOFF_50_ITEMS", internal_frequency="ONETIME"
    )
    pack = StripePriceAdapter.validate_python(raw, api_version=stripe.api_version)
    assert await store(pack)
    assert not await store(pack)
    gold = StripePriceAdapter.validate_python(
        build_price().to_dict(), api_version=stripe.api_version
    )
    with pytest.raises(ValueError, match="already assigned"):
        await store(gold)
    [saved] = await db_connection.exec(select(models.ProductPrice))
    assert saved.is_current and saved.product_id == models.ProductID.ONEOFF_50_ITEMS


@pytest.mark.asyncio
@pytest.mark.parametrize("interactive", [False, True])
async def test_sync_continues_past_missing_ids_and_failed_workflows(
    config: models.AppConfig,
    db_connection: DBConnection,
    interactive: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mountaineer_billing.cli import sync_down

    customers = next(
        e for e in sync_down.SYNC_DOWN_ENDPOINTS if e.object_type == "customer"
    )
    monkeypatch.setattr(sync_down, "SYNC_DOWN_ENDPOINTS", (customers,))
    batch = FakeListResponse(
        [{}, build_customer(customer_id="cus_a"), build_customer(customer_id="cus_b")]
    )
    output = StringIO()
    console = Console(
        file=output,
        force_interactive=interactive,
        force_terminal=interactive,
        color_system=None,
        width=120,
    )
    with (
        patch("stripe.Customer.list", return_value=batch),
        patch.object(
            sync_down.MaterializeSubscriptions,
            "run",
            side_effect=[RuntimeError("offline"), None],
        ) as submit,
        RichSyncDownReporter(console=console) as reporter,
    ):
        result = await StripeSyncDown(config).sync_objects(
            db_connection, reporter=reporter if interactive else None
        )
    assert result.synced_counts == {"customer": 2}
    assert result.customers_enqueued == 1
    assert [call.kwargs["stripe_customer_id"] for call in submit.await_args_list] == [
        "cus_a",
        "cus_b",
    ]
    if interactive:
        assert "2 skipped" in output.getvalue()


@pytest.mark.parametrize(
    "seconds, expected", [(0.2, "<1s"), (59.6, "1m00s"), (3661, "1h01m01s")]
)
def test_format_duration(seconds: float, expected: str) -> None:
    from mountaineer_billing.cli.sync_down import format_duration

    assert format_duration(seconds) == expected


@pytest.mark.asyncio
async def test_sync_down_rejects_empty_typed_payload_before_writing(
    config: models.AppConfig, db_connection: DBConnection
) -> None:
    from mountaineer_billing.stripe.types import StripeChargeAdapter

    with (
        patch("stripe.Charge.list", return_value=FakeListResponse([{"id": "ch_1"}])),
        patch.object(StripeChargeAdapter, "validate_python", return_value=None),
        pytest.raises(ValueError, match="Empty Stripe payload for ch_1"),
    ):
        await StripeSyncDown(config).sync_objects(db_connection)
    assert await db_connection.exec(select(models.StripeObject)) == []


def test_no_throughput_report_before_first_object(config: models.AppConfig) -> None:
    from mountaineer_billing.cli.sync_down import EndpointSyncProgress

    output = StringIO()
    sync = StripeSyncDown(config)
    sync.progress_log_interval_seconds = 0
    with RichSyncDownReporter(console=Console(file=output)) as reporter:
        sync._maybe_log_endpoint_progress(
            progress=EndpointSyncProgress("price", started_at=0),
            synced_count=0,
            reporter=reporter,
        )
    assert output.getvalue() == ""
