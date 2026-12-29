from unittest.mock import patch

import pytest
import stripe
from iceaxe import DBConnection, select

from mountaineer_billing.__tests__ import conf_models as models
from mountaineer_billing.cli.sync_up import (
    INTERNAL_FREQUENCY_KEY,
    INTERNAL_PRICE_ID_KEY,
    INTERNAL_PRODUCT_ID_KEY,
    BillingSync,
    RemotePrice,
    RemoteProduct,
    SyncDiff,
)


@pytest.mark.parametrize(
    "product_a, product_b, expected_equality",
    [
        (
            RemoteProduct(id="1", name="product_a"),
            RemoteProduct(id=None, name="product_a"),
            True,
        ),
        (
            RemoteProduct(id="1", name="product_a"),
            RemoteProduct(id="5", name="product_a"),
            True,
        ),
        (
            RemoteProduct(id="1", name="product_a"),
            RemoteProduct(id="1", name="product_b"),
            False,
        ),
    ],
)
def test_product_equality_ignores_id(
    product_a: RemoteProduct, product_b: RemoteProduct, expected_equality: bool
) -> None:
    """
    We use equality override operators to determine whether we need
    to update an object.

    """
    assert (product_a == product_b) is expected_equality


@pytest.mark.parametrize(
    "price_a, price_b, expected_equality",
    [
        (
            RemotePrice(
                id="1",
                product="product_a",
                unit_amount=1,
                currency="usd",
            ),
            RemotePrice(
                id=None,
                product="product_a",
                unit_amount=1,
                currency="usd",
            ),
            True,
        ),
        (
            RemotePrice(
                id="1",
                product="product_a",
                unit_amount=1,
                currency="usd",
            ),
            RemotePrice(
                id="5",
                product="product_a",
                unit_amount=1,
                currency="usd",
            ),
            True,
        ),
        (
            RemotePrice(
                id="1",
                product="product_a",
                unit_amount=1,
                currency="usd",
            ),
            RemotePrice(
                id="1",
                product="product_b",
                unit_amount=1,
                currency="usd",
            ),
            False,
        ),
        (
            RemotePrice(
                id="1",
                product="product_a",
                recurring=RemotePrice.RecurringDefinition(
                    interval="day", usage_type="licensed"
                ),
                unit_amount=1,
                currency="usd",
            ),
            RemotePrice(
                id="1",
                product="product_a",
                recurring=RemotePrice.RecurringDefinition(
                    interval="day", usage_type="metered"
                ),
                unit_amount=1,
                currency="usd",
            ),
            False,
        ),
    ],
)
def test_price_equality_ignores_id(
    price_a: RemotePrice, price_b: RemotePrice, expected_equality: bool
) -> None:
    """
    We use equality override operators to determine whether we need
    to update an object.

    """
    assert (price_a == price_b) is expected_equality


@pytest.mark.parametrize("currency", ["USD", "usd1"])
def test_remote_price_requires_canonical_currency(currency: str) -> None:
    with pytest.raises(ValueError, match="currency"):
        RemotePrice(product="prod_test", unit_amount=200, currency=currency)


@pytest.mark.asyncio
async def test_calculate_sync_diff_empty_remote(
    config: models.AppConfig,
    db_connection: DBConnection,
) -> None:
    """
    Test calculating sync diff when we have no remote stripe products.
    """
    with (
        patch("stripe.Product.list") as mock_product_list,
        patch("stripe.Price.list") as mock_price_list,
    ):
        mock_product_list.return_value.auto_paging_iter.return_value = []
        mock_price_list.return_value.auto_paging_iter.return_value = []

        syncer = BillingSync(config=config)
        sync_diff = await syncer.calculate_sync_diff(
            products=config.BILLING_PRODUCTS,
            db_connection=db_connection,
        )

    # All local products should be marked for creation
    assert len(sync_diff.products_to_create) == len(config.BILLING_PRODUCTS)
    assert len(sync_diff.products_to_update) == 0

    # All prices should be marked for creation
    total_prices = sum(len(product.prices) for product in config.BILLING_PRODUCTS)
    assert len(sync_diff.prices_to_create) == total_prices
    assert len(sync_diff.prices_to_store_locally) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("duplicate", [False, True])
async def test_calculate_sync_diff_existing_remote(
    duplicate: bool,
    config: models.AppConfig,
    db_connection: DBConnection,
) -> None:
    """
    Test calculating sync diff when remote products already exist.
    """
    existing_products = []
    existing_prices = []

    for i, product in enumerate(config.BILLING_PRODUCTS):
        remote_product = stripe.Product.construct_from(
            {
                "id": f"product_{i + 1}",
                "name": product.name,
                "metadata": {"internal_id": product.id},
                "marketing_features": [
                    {"name": feature} for feature in product.marketing_features
                ],
            },
            key="test_stripe_key",
        )
        existing_products.append(remote_product)

        for j, price in enumerate(product.prices):
            remote_price = stripe.Price.construct_from(
                {
                    "id": f"price_{i + 1}_{j + 1}",
                    "product": f"product_{i + 1}",
                    "unit_amount": price.cost,
                    "currency": price.currency,
                    "recurring": {
                        "interval": price.frequency.value.lower(),
                        "usage_type": "licensed",
                    }
                    if price.frequency.value.lower() != "onetime"
                    else None,
                    "metadata": {
                        INTERNAL_PRODUCT_ID_KEY: str(product.id),
                        INTERNAL_PRICE_ID_KEY: str(price.id),
                        INTERNAL_FREQUENCY_KEY: price.frequency.value,
                    },
                },
                key="test_stripe_key",
            )
            existing_prices.append(remote_price)

    with (
        patch("stripe.Product.list") as mock_product_list,
        patch("stripe.Price.list") as mock_price_list,
    ):
        mock_product_list.return_value.auto_paging_iter.return_value = existing_products
        mock_price_list.return_value.auto_paging_iter.return_value = existing_prices

        syncer = BillingSync(config=config)
        if duplicate:
            copied = existing_prices[0].to_dict()
            copied["id"] = "price_duplicate"
            existing_prices.append(stripe.Price.construct_from(copied, None))
            with pytest.raises(ValueError, match="Multiple Stripe prices"):
                await syncer.calculate_sync_diff(config.BILLING_PRODUCTS, db_connection)
            return
        sync_diff = await syncer.calculate_sync_diff(
            products=config.BILLING_PRODUCTS,
            db_connection=db_connection,
        )

    assert len(sync_diff.products_to_create) == 0
    assert len(sync_diff.products_to_update) == 0

    assert len(sync_diff.prices_to_create) == 0
    total_prices = sum(len(product.prices) for product in config.BILLING_PRODUCTS)
    assert len(sync_diff.prices_to_store_locally) == total_prices


@pytest.mark.asyncio
async def test_sync_products_dry_run(
    config: models.AppConfig,
    db_connection: DBConnection,
) -> None:
    """
    Test that dry run mode doesn't make any changes.
    """
    with (
        patch("stripe.Product.create") as mock_product_create,
        patch("stripe.Price.create") as mock_price_create,
        patch("stripe.Product.list") as mock_product_list,
        patch("stripe.Price.list") as mock_price_list,
    ):
        mock_product_list.return_value.auto_paging_iter.return_value = []
        mock_price_list.return_value.auto_paging_iter.return_value = []

        syncer = BillingSync(config=config)
        sync_diff = await syncer.sync_products(
            products=config.BILLING_PRODUCTS,
            db_connection=db_connection,
            dry_run=True,
        )

    assert len(sync_diff.products_to_create) == len(config.BILLING_PRODUCTS)
    mock_product_create.assert_not_called()
    mock_price_create.assert_not_called()

    product_query = select(models.ProductPrice)
    products = await db_connection.exec(product_query)
    assert len(products) == 0


@pytest.mark.asyncio
async def test_sync_products_with_confirmation(
    config: models.AppConfig,
    db_connection: DBConnection,
) -> None:
    """
    Test sync with user confirmation.
    """
    current_product_id = 0
    current_price_id = 0

    def create_product_side_effect(
        name: str, metadata: dict[str, str], **kwargs: object
    ) -> stripe.Product:
        nonlocal current_product_id
        current_product_id += 1

        return stripe.Product.construct_from(
            {
                "id": f"product_{current_product_id}",
                "name": name,
                "metadata": metadata,
            },
            key="test_stripe_key",
        )

    def create_price_side_effect(
        product: str,
        unit_amount: int,
        currency: str,
        recurring: dict[str, str] | None = None,
        metadata: dict[str, str] | None = None,
        **kwargs: object,
    ) -> stripe.Price:
        nonlocal current_price_id
        current_price_id += 1

        price_obj: dict[str, object] = {
            "id": f"price_{current_price_id}",
            "product": product,
            "unit_amount": unit_amount,
            "currency": currency,
        }
        if recurring:
            price_obj["recurring"] = recurring
        if metadata:
            price_obj["metadata"] = metadata

        return stripe.Price.construct_from(
            price_obj,
            key="test_stripe_key",
        )

    with (
        patch("stripe.Product.create") as mock_product_create,
        patch("stripe.Price.create") as mock_price_create,
        patch("stripe.Product.list") as mock_product_list,
        patch("stripe.Price.list") as mock_price_list,
        patch("builtins.input") as mock_input,
    ):
        mock_product_create.side_effect = create_product_side_effect
        mock_price_create.side_effect = create_price_side_effect
        mock_product_list.return_value.auto_paging_iter.return_value = []
        mock_price_list.return_value.auto_paging_iter.return_value = []
        mock_input.return_value = "y"

        syncer = BillingSync(config=config)
        sync_diff = await syncer.sync_products(
            products=config.BILLING_PRODUCTS,
            db_connection=db_connection,
        )

    assert len(sync_diff.products_to_create) == len(config.BILLING_PRODUCTS)
    assert mock_product_create.call_count == len(config.BILLING_PRODUCTS)

    total_prices = sum(len(product.prices) for product in config.BILLING_PRODUCTS)
    assert mock_price_create.call_count == total_prices

    product_query = select(models.ProductPrice)
    products = await db_connection.exec(product_query)
    assert len(products) == total_prices


@pytest.mark.asyncio
async def test_sync_products_user_cancels(
    config: models.AppConfig,
    db_connection: DBConnection,
) -> None:
    """
    Test that sync is cancelled when user declines.
    """
    with (
        patch("stripe.Product.create") as mock_product_create,
        patch("stripe.Price.create") as mock_price_create,
        patch("stripe.Product.list") as mock_product_list,
        patch("stripe.Price.list") as mock_price_list,
        patch("builtins.input") as mock_input,
    ):
        mock_product_list.return_value.auto_paging_iter.return_value = []
        mock_price_list.return_value.auto_paging_iter.return_value = []
        mock_input.return_value = "n"

        syncer = BillingSync(config=config)
        sync_diff = await syncer.sync_products(
            products=config.BILLING_PRODUCTS,
            db_connection=db_connection,
        )

    assert len(sync_diff.products_to_create) == len(config.BILLING_PRODUCTS)
    mock_product_create.assert_not_called()
    mock_price_create.assert_not_called()

    product_query = select(models.ProductPrice)
    products = await db_connection.exec(product_query)
    assert len(products) == 0


@pytest.mark.asyncio
async def test_store_price_mapping_avoids_duplicates(
    config: models.AppConfig,
    db_connection: DBConnection,
) -> None:
    """
    Test that price mappings aren't duplicated when they already exist.
    """
    syncer = BillingSync(config=config)

    product = config.BILLING_PRODUCTS[0]
    price = product.prices[0]
    remote_price = RemotePrice(
        id="price_123",
        product="product_123",
        unit_amount=price.cost,
        currency=price.currency,
    )

    changes = SyncDiff(prices_to_store_locally=[(product, price, remote_price)])
    await syncer._apply_sync_changes(changes, db_connection)
    await syncer._apply_sync_changes(changes, db_connection)

    product_query = select(models.ProductPrice).where(
        models.ProductPrice.product_id == product.id,
        models.ProductPrice.price_id == price.id,
    )
    products = await db_connection.exec(product_query)
    assert len(products) == 1
    assert products[0].stripe_price_id == "price_123"


@pytest.mark.asyncio
async def test_sync_diff_model() -> None:
    """
    Test that the SyncDiff model works correctly.
    """
    diff = SyncDiff()
    assert len(diff.products_to_create) == 0
    assert len(diff.products_to_update) == 0
    assert len(diff.prices_to_create) == 0
    assert len(diff.prices_to_store_locally) == 0

    from mountaineer_billing.__tests__.conf_models import ProductID
    from mountaineer_billing.products import LicensedProduct

    product = LicensedProduct(
        id=ProductID.SUBSCRIPTION_SILVER,
        name="Test Product",
        entitlements=[],
        prices=[],
    )
    diff.products_to_create.append(product)
    assert len(diff.products_to_create) == 1


@pytest.mark.parametrize(
    "frequency, interval",
    [
        (models.PriceBillingInterval.DAY, "day"),
        (models.PriceBillingInterval.WEEK, "week"),
        (models.PriceBillingInterval.MONTH, "month"),
        (models.PriceBillingInterval.YEAR, "year"),
    ],
)
def test_stripe_recurring_interval(
    frequency: models.PriceBillingInterval, interval: str
) -> None:
    from mountaineer_billing.cli.sync_up import get_recurring_interval

    assert get_recurring_interval(frequency) == interval


def test_price_creation_requires_remote_product_and_known_billing_interval(
    config: models.AppConfig,
) -> None:
    from mountaineer_billing.cli.sync_up import get_recurring_interval

    sync = BillingSync(config)
    product = config.BILLING_PRODUCTS[0]
    price = product.prices[0]
    with pytest.raises(ValueError, match="Unknown recurring"):
        get_recurring_interval(models.PriceBillingInterval.ONETIME)
    with pytest.raises(ValueError, match="does not have an ID"):
        sync.build_new_remote_price(product, price, RemoteProduct(name="Gold"))
    with pytest.raises(ValueError, match="Unknown billing interval"):
        sync.build_new_remote_price(
            product,
            price.model_copy(update={"frequency": "quarter"}),
            RemoteProduct(name="Gold", id="prod_gold"),
        )


def test_remote_product_and_price_are_distinct() -> None:
    product = RemoteProduct(id="prod", name="Gold")
    price = RemotePrice(product="prod", currency="usd", unit_amount=1)
    assert product != price and price != product


@pytest.mark.asyncio
async def test_sync_updates_product_and_reuses_matching_price(
    config: models.AppConfig,
    db_connection: DBConnection,
) -> None:
    from mountaineer_billing.__tests__.cli.test_sync_down import build_price

    gold, pack = config.BILLING_PRODUCTS
    with (
        patch("stripe.Product.list") as products,
        patch("stripe.Price.list") as prices,
        patch("stripe.Product.modify") as modify,
        patch("stripe.Price.create") as create,
        patch("builtins.input", return_value="yes") as confirm,
    ):
        products.return_value.auto_paging_iter.return_value = [
            {"id": "prod_unmanaged", "name": "Other"},
            {
                "id": "prod_test",
                "name": "Old Gold",
                "metadata": {"internal_id": gold.id},
            },
            {
                "id": "prod_pack",
                "name": pack.name,
                "metadata": {"internal_id": pack.id},
            },
        ]
        prices.return_value.auto_paging_iter.return_value = [build_price()]
        create.return_value = {
            "id": "price_pack",
            "product": "prod_pack",
            "unit_amount": 1999,
            "currency": "usd",
        }
        await BillingSync(config).sync_products(config.BILLING_PRODUCTS, db_connection)
    confirm.assert_called_once()
    modify.assert_called_once_with(
        "prod_test",
        name=gold.name,
        metadata={"internal_id": gold.id},
        marketing_features=[],
        api_key=config.STRIPE_API_KEY,
    )
    create.assert_called_once()
    assert create.call_args.kwargs["product"] == "prod_pack"
    rows = await db_connection.exec(select(models.ProductPrice))
    assert {row.product_id: row.stripe_price_id for row in rows} == {
        gold.id: "price_test",
        pack.id: "price_pack",
    }


@pytest.mark.asyncio
async def test_empty_catalog_needs_no_confirmation(
    config: models.AppConfig, db_connection: DBConnection
) -> None:
    with (
        patch("stripe.Product.list"),
        patch("stripe.Price.list"),
        patch("builtins.input") as confirm,
    ):
        assert await BillingSync(config).sync_products([], db_connection) == SyncDiff()
    confirm.assert_not_called()
    assert await db_connection.exec(select(models.ProductPrice)) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "invalid, error",
    [
        ("listed", "has no ID"),
        ("update", "does not have an ID"),
        ("created", "No remote product ID"),
        ("price", "Remote price does not have an ID"),
    ],
)
async def test_incomplete_remote_catalog_cannot_create_local_mapping(
    config: models.AppConfig, db_connection: DBConnection, invalid: str, error: str
) -> None:
    gold = config.BILLING_PRODUCTS[0]
    if invalid == "update":
        gold = gold.model_copy(update={"prices": []})
    remote = {"name": "Old", "metadata": {"internal_id": gold.id}}
    with (
        patch("stripe.Product.list") as products,
        patch("stripe.Price.list"),
        patch("stripe.Product.create") as create,
        patch("stripe.Product.modify") as modify,
        patch("stripe.Price.create") as price,
        patch("builtins.input", return_value="y"),
    ):
        if invalid in ("listed", "update"):
            products.return_value.auto_paging_iter.return_value = [
                {**remote, "id": None if invalid == "listed" else ""}
            ]
        create.return_value = {
            **remote,
            "id": None if invalid == "created" else "prod_gold",
        }
        price.return_value = {
            "product": "prod_gold",
            "unit_amount": 2999,
            "currency": "usd",
        }
        with pytest.raises(ValueError, match=error):
            await BillingSync(config).sync_products([gold], db_connection)
    modify.assert_not_called()
    assert await db_connection.exec(select(models.ProductPrice)) == []
