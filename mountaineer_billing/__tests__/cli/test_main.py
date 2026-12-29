from unittest.mock import patch

import pytest
from click import UsageError
from click.testing import CliRunner
from iceaxe import DBConnection

from mountaineer.config import ConfigBase, register_config_in_context, unregister_config

from mountaineer_billing.__tests__ import conf_models as models
from mountaineer_billing.cli.main import billing_sync, load_sync_config
from mountaineer_billing.config import BillingConfig


def test_sync_up_dry_run_uses_registered_database(
    db_connection: DBConnection,
    config: models.AppConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MOUNTAINEER_BILLING_CONFIG", raising=False)
    with (
        patch("stripe.Product.list") as products,
        patch("stripe.Price.list") as prices,
        patch("stripe.Product.create") as create,
    ):
        result = CliRunner().invoke(billing_sync, ["up", "--dry-run"])
    assert result.exit_code == 0, result.exception
    products.assert_called_once_with(limit=50, api_key=config.STRIPE_API_KEY)
    prices.assert_called_once_with(limit=50, api_key=config.STRIPE_API_KEY)
    create.assert_not_called()


@pytest.mark.parametrize("kind", ["instance", "factory", "class"])
def test_load_sync_config_from_application(
    kind: str, config: models.AppConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Application(models.AppConfig):
        def __init__(self) -> None:
            super().__init__(**dict(config))

    target = {"instance": config, "factory": lambda: config, "class": Application}[kind]
    monkeypatch.setattr(models, "settings", target, raising=False)
    separator = "." if kind == "instance" else ":"
    with register_config_in_context(config):
        loaded = load_sync_config(f"{models.__name__}{separator}settings")
    assert loaded.model_dump() == config.model_dump()


@pytest.mark.parametrize(
    "path, error",
    [
        (None, "Provide --config"),
        ("AppConfig", "Config import paths"),
        ("missing_billing_app:Config", "Could not import config module"),
        ("builtins.Missing", "was not found"),
        ("builtins:None", "zero-argument factory"),
        ("builtins:max", "zero-argument factory"),
        ("builtins:len", "zero-argument factory"),
        ("builtins:dict", "must inherit from BillingConfig"),
    ],
)
def test_invalid_config_is_a_cli_usage_error(
    config: models.AppConfig,
    path: str | None,
    error: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MOUNTAINEER_BILLING_CONFIG", raising=False)
    with register_config_in_context(config):
        unregister_config()
        result = CliRunner().invoke(
            billing_sync, ["up", "--config", path] if path else ["up"]
        )
    assert result.exit_code == 2
    assert error in result.stderr


def test_billing_config_requires_mountaineer_and_database(
    config: models.AppConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    class WithoutDB(ConfigBase, BillingConfig):
        pass

    for target, missing in [
        (BillingConfig, "ConfigBase"),
        (WithoutDB, "DatabaseConfig"),
    ]:
        settings = target.model_construct(**dict(config))
        monkeypatch.setattr(models, "settings", settings, raising=False)
        with pytest.raises(UsageError, match=missing):
            load_sync_config(f"{models.__name__}:settings")
