from unittest.mock import call, patch

import pytest
import stripe
from iceaxe import DBConnection, select

from mountaineer_billing.__tests__ import conf_models as models
from mountaineer_billing.__tests__.cli.catalog import advertised_catalog, build_price
from mountaineer_billing.cli.sync_up import (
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
@pytest.mark.parametrize("dry_run", [True, False], ids=["preview", "declined"])
async def test_unconfirmed_sync_reports_the_diff_without_writing(
    config: models.AppConfig, db_connection: DBConnection, dry_run: bool
) -> None:
    with (
        patch("stripe.Product.list"),
        patch("stripe.Price.list"),
        patch("stripe.Product.create") as create_product,
        patch("stripe.Price.create") as create_price,
        patch("builtins.input", return_value="n") as prompt,
    ):
        diff = await BillingSync(config).sync_products(
            config.BILLING_PRODUCTS, db_connection, dry_run=dry_run
        )
    assert diff.products_to_create == config.BILLING_PRODUCTS
    assert diff.prices_to_create == [
        (product, product.prices[0], "") for product in config.BILLING_PRODUCTS
    ]
    assert not diff.products_to_update and not diff.prices_to_store_locally
    assert prompt.call_count == (0 if dry_run else 1)
    create_product.assert_not_called()
    create_price.assert_not_called()
    assert await db_connection.exec(select(models.ProductPrice)) == []


@pytest.mark.asyncio
async def test_sync_creates_the_advertised_prices_once(
    config: models.AppConfig,
    db_connection: DBConnection,
) -> None:
    gold, pack = config.BILLING_PRODUCTS
    products, prices = advertised_catalog()
    remote_products = [stripe.Product.construct_from(p, None) for p in products]
    remote_prices = [
        stripe.Price.construct_from(dict(p, id=price_id), None)
        for p, price_id in zip(prices, ("price_gold", "price_pack"), strict=True)
    ]
    with (
        patch("stripe.Product.list") as list_products,
        patch("stripe.Price.list") as list_prices,
        patch("stripe.Product.create", side_effect=remote_products) as create_product,
        patch("stripe.Price.create", side_effect=remote_prices) as create_price,
        patch("stripe.Product.modify") as modify,
        patch("builtins.input", return_value="y"),
    ):
        sync = BillingSync(config)
        await sync.sync_products(config.BILLING_PRODUCTS, db_connection)
        assert [c.kwargs["metadata"] for c in create_product.call_args_list] == [
            p["metadata"] for p in products
        ]
        assert create_price.call_args_list == [
            call(api_key=config.STRIPE_API_KEY, **price) for price in prices
        ]
        rows = await db_connection.exec(select(models.ProductPrice))
        assert {r.product_id: r.stripe_price_id for r in rows} == {
            gold.id: "price_gold",
            pack.id: "price_pack",
        }
        list_products.return_value.auto_paging_iter.return_value = remote_products
        list_prices.return_value.auto_paging_iter.return_value = remote_prices
        replay = await sync.sync_products(config.BILLING_PRODUCTS, db_connection)
        assert not replay.products_to_create and not replay.prices_to_create
        assert len(replay.prices_to_store_locally) == 2
        modify.assert_not_called()
        assert len(await db_connection.exec(select(models.ProductPrice))) == 2


@pytest.mark.asyncio
async def test_duplicate_remote_prices_are_ambiguous(
    config: models.AppConfig,
    db_connection: DBConnection,
) -> None:
    gold = config.BILLING_PRODUCTS[0]
    with patch("stripe.Product.list") as products, patch("stripe.Price.list") as prices:
        products.return_value.auto_paging_iter.return_value = [
            {"id": "prod_test", "name": gold.name, "metadata": {"internal_id": gold.id}}
        ]
        prices.return_value.auto_paging_iter.return_value = [
            build_price(),
            build_price(stripe_price_id="price_duplicate"),
        ]
        with pytest.raises(ValueError, match="Multiple Stripe prices"):
            await BillingSync(config).sync_products([gold], db_connection)
    assert await db_connection.exec(select(models.ProductPrice)) == []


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
