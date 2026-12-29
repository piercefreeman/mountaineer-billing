from __future__ import annotations

from statistics import median
from time import perf_counter
from uuid import uuid4

import pytest
from pydantic import ValidationError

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
