from __future__ import annotations

from pathlib import Path
from statistics import median
from time import perf_counter
from uuid import uuid4

import pytest
from pydantic import BaseModel, TypeAdapter, ValidationError

from mountaineer_billing.__tests__.daemons.payloads import (
    API_VERSION,
    build_checkout_session_payload,
    build_customer_payload,
    build_price_payload,
    build_product_payload,
)
from mountaineer_billing.stripe.types import (
    VERSION_DISCRIMINATOR_FIELD,
    StripeCheckoutSessionAdapter,
)

WARM_ITERATIONS = 100
COLD_ROUND_TRIP_MAX_SECONDS = 3.0
WARM_DESERIALIZE_MEDIAN_MAX_SECONDS = 0.005
WARM_SERIALIZE_MEDIAN_MAX_SECONDS = 0.005


def _load_checkout_session_payload() -> tuple[str, dict]:
    user_id = uuid4()
    product = build_product_payload(
        product_id="prod_type_benchmark",
        name="Type Benchmark Product",
    )
    price = build_price_payload(
        price_id="price_type_benchmark",
        product=product,
        unit_amount=2999,
        recurring_interval="month",
    )
    customer = build_customer_payload(
        customer_id="cus_type_benchmark",
        user_id=user_id,
    )
    payload = build_checkout_session_payload(
        session_id="cs_type_benchmark",
        customer=customer,
        price=price,
        client_reference_id=str(user_id),
        mode="subscription",
        payment_intent_id="pi_type_benchmark",
        subscription_id="sub_type_benchmark",
        invoice_id="in_type_benchmark",
    )
    return API_VERSION, payload


def test_checkout_session_round_trip_is_fast() -> None:
    api_version, payload = _load_checkout_session_payload()

    cold_started = perf_counter()
    model = StripeCheckoutSessionAdapter.validate_python(
        payload,
        api_version=api_version,
    )
    assert model is not None
    serialized = model.model_dump(mode="json")
    cold_elapsed = perf_counter() - cold_started

    deserialize_timings: list[float] = []
    serialize_timings: list[float] = []

    for _ in range(WARM_ITERATIONS):
        deserialize_started = perf_counter()
        model = StripeCheckoutSessionAdapter.validate_python(
            payload,
            api_version=api_version,
        )
        deserialize_timings.append(perf_counter() - deserialize_started)

        assert model is not None
        serialize_started = perf_counter()
        serialized = model.model_dump(mode="json")
        serialize_timings.append(perf_counter() - serialize_started)

    assert model.id == payload["id"]
    assert serialized["id"] == payload["id"]
    assert serialized["customer"]["email"] == payload["customer"]["email"]
    assert serialized[VERSION_DISCRIMINATOR_FIELD] == api_version
    assert cold_elapsed < COLD_ROUND_TRIP_MAX_SECONDS, (
        f"cold round trip took {cold_elapsed:.3f}s, "
        f"expected under {COLD_ROUND_TRIP_MAX_SECONDS:.3f}s"
    )
    assert median(deserialize_timings) < WARM_DESERIALIZE_MEDIAN_MAX_SECONDS, (
        "warm deserialize median took "
        f"{median(deserialize_timings):.6f}s, "
        f"expected under {WARM_DESERIALIZE_MEDIAN_MAX_SECONDS:.6f}s"
    )
    assert median(serialize_timings) < WARM_SERIALIZE_MEDIAN_MAX_SECONDS, (
        "warm serialize median took "
        f"{median(serialize_timings):.6f}s, "
        f"expected under {WARM_SERIALIZE_MEDIAN_MAX_SECONDS:.6f}s"
    )


@pytest.mark.parametrize("api_version", ["2025-03-31.basil", "2026-03-25.dahlia"])
@pytest.mark.parametrize("account_type", ["account", "self", "stripe"])
def test_checkout_merchant_of_record_round_trip(
    api_version: str, account_type: str
) -> None:
    from mountaineer_billing.stripe.v2025_03_31_basil.models.checkout import (
        Session as BasilSession,
    )
    from mountaineer_billing.stripe.v2026_03_25_dahlia.models.checkout import (
        Session as DahliaSession,
    )

    _, payload = _load_checkout_session_payload()
    payload[VERSION_DISCRIMINATOR_FIELD] = api_version
    payload["automatic_tax"] = {
        "enabled": True,
        "liability": {"type": account_type},
        "status": "complete",
    }
    payload["invoice_creation"] = {
        "enabled": True,
        "invoice_data": {"issuer": {"type": account_type}},
    }
    model = StripeCheckoutSessionAdapter.validate_python(
        payload, api_version=api_version
    )
    assert model is not None
    serialized = model.model_dump(mode="json")
    restored = StripeCheckoutSessionAdapter.validate_python(serialized)
    assert isinstance(restored, (BasilSession, DahliaSession))
    assert restored.automatic_tax.liability is not None
    assert restored.automatic_tax.liability.type == account_type
    assert restored.invoice_creation is not None
    assert restored.invoice_creation.invoice_data.issuer is not None
    assert restored.invoice_creation.invoice_data.issuer.type == account_type
    payload["automatic_tax"]["liability"]["type"] = "unknown"
    with pytest.raises(ValidationError):
        StripeCheckoutSessionAdapter.validate_python(payload, api_version=api_version)


@pytest.mark.parametrize("as_model", [False, True])
def test_explicit_version_must_match_even_after_validation(as_model: bool) -> None:
    version, payload = _load_checkout_session_payload()
    model = StripeCheckoutSessionAdapter.validate_python(payload, api_version=version)
    assert model is not None
    with pytest.raises(ValueError, match="discriminator"):
        StripeCheckoutSessionAdapter.validate_python(
            model if as_model else model.model_dump(mode="json"),
            api_version="2023-08-16",
        )


def test_registry_refresh_after_missing_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mountaineer_billing import stripe

    stripe.refresh_registry()
    with monkeypatch.context() as isolated:
        isolated.setattr(stripe, "__file__", str(tmp_path / "__init__.py"))
        assert stripe.available_versions() == ()
    stripe.refresh_registry()
    assert API_VERSION in stripe.available_versions()
    models = stripe.import_models(API_VERSION)
    assert models.__name__.endswith(
        f"{stripe.get_version_metadata(API_VERSION).package_name}.models"
    )
    with pytest.raises(KeyError, match="has not been generated"):
        stripe.import_models("unknown")


@pytest.mark.parametrize(
    "raw, error, message",
    [
        ([], TypeError, "mapping or BaseModel"),
        ({}, ValueError, "discriminator"),
        ({VERSION_DISCRIMINATOR_FIELD: 123}, ValueError, "discriminator"),
        (
            {VERSION_DISCRIMINATOR_FIELD: "unknown"},
            ValueError,
            "Unsupported Stripe API version",
        ),
    ],
)
def test_invalid_versioned_payloads(
    raw: object, error: type[Exception], message: str
) -> None:
    with pytest.raises(error, match=message):
        StripeCheckoutSessionAdapter.validate_python(raw)


def test_payload_version_does_not_modify_the_raw_event() -> None:
    from mountaineer_billing.models import payload_with_api_version

    version, raw = _load_checkout_session_payload()
    raw.pop(VERSION_DISCRIMINATOR_FIELD, None)
    with pytest.raises(ValueError, match="api_version is required"):
        payload_with_api_version(raw, api_version=None)
    typed = StripeCheckoutSessionAdapter.validate_python(
        payload_with_api_version(raw, api_version=version)
    )
    assert typed is not None and typed.id == raw["id"]
    assert VERSION_DISCRIMINATOR_FIELD not in raw


class Receipt(BaseModel):
    id: str


def test_lazy_model_without_generated_discriminator_round_trips() -> None:
    from mountaineer_billing.type_helpers import (
        LazyAdapter,
        LazyPayloadBase,
        make_lazy_payload_type,
    )

    adapter = LazyAdapter[Receipt](
        registry={"v1": (__name__, "Receipt")},
        discriminator_field="version",
        package=None,
        label="receipt",
    )

    class ReceiptSummary(BaseModel):
        total: int

    class Payload(LazyPayloadBase):
        pass

    Payload.adapter = adapter

    receipt = Receipt(id="rcpt_1")
    raw = {"id": receipt.id, "version": "v1"}
    assert adapter.serialize_python(receipt) == raw
    assert adapter.model_type_for_api_version("v1") is Receipt
    assert adapter.serialize_python(raw) == raw
    assert adapter.serialize_python(ReceiptSummary(total=50)) == {"total": 50}
    assert TypeAdapter(Payload).validate_python(raw) == receipt
    assert TypeAdapter(Payload).json_schema() == {"title": "Payload", "type": "object"}
    nullable = make_lazy_payload_type(
        "OptionalReceipt", adapter, module_name=__name__, nullable=True
    )
    assert TypeAdapter(nullable).json_schema() == {
        "title": "OptionalReceipt",
        "type": "object",
    }
    assert TypeAdapter(nullable).validate_python(None) is None


def test_relative_model_requires_package() -> None:
    from mountaineer_billing.type_helpers import LazyAdapter

    adapter = LazyAdapter[Receipt](
        registry={"v1": (".models", "Receipt")},
        discriminator_field="version",
        package=None,
        label="receipt",
    )
    with pytest.raises(ValueError, match="package context"):
        adapter.validate_python(Receipt(id="rcpt_1"))
