# Stripe Types

Each supported Stripe API version has its own generated Pydantic models. Use
the aliases in `mountaineer_billing.stripe.types` to work with all versions.
For example, every supported subscription has an `id` field.

```python
from mountaineer_billing.stripe.types import StripeSubscriptionPayload


def subscription_id(subscription: StripeSubscriptionPayload) -> str | None:
    return subscription.id if subscription is not None else None
```

Use direct attribute access for shared fields. If Stripe moves a field, as
it did with `current_period_start` on subscriptions, isolate the version
difference in a helper and test both payload shapes.

Run `make ci-lint` to check formatting, annotations, and types. The type
checker covers the library, the tests, and the versioned aliases. It skips
checking the generated model files themselves.

## Goal

We generate versioned Pydantic packages under `mountaineer_billing/stripe/v*/models` and expose repo-level aliases in `mountaineer_billing/stripe/types.py`.

Those aliases represent payload families we actually store and operate on:

- `event`
- `charge`
- `checkout.session`
- `customer`
- `invoice`
- `payment_intent`
- `price`
- `product`
- `subscription`

The design goal is:

- ty should reason about all generated versions together
- runtime should only import the specific Stripe version needed for the payload being validated

## Why We Do Not Use A Normal `TypeAdapter`

The straightforward implementation is a discriminated union like:

```python
StripeEventPayload = Annotated[
    v2023_08_16_event | v2024_04_03_event | ...,
    Field(discriminator="mountaineer_billing_api_version"),
]
StripeEventAdapter = TypeAdapter(StripeEventPayload)
```

That works functionally, but it has the wrong runtime behavior for this project:

- every generated model module must be imported up front
- Pydantic builds the full discriminated-union validator eagerly
- import time grows with every additional Stripe version we support
- importing `mountaineer_billing.stripe.types` becomes coupled to the entire generated model tree

That is the opposite of what we want in normal app startup paths.

## Static Types Versus Runtime Types

`mountaineer_billing/stripe/types.py` deliberately behaves differently depending on whether code is being type-checked or executed.

Under `TYPE_CHECKING`:

- each alias is a real union of all generated versions
- static analyzers can see the entire supported surface area
- if our application code accesses a field that is not present across the union, type checking should complain

At runtime:

- those aliases are replaced with lightweight wrapper types built by `make_lazy_payload_type(...)`
- the wrapper delegates validation to `LazyAdapter`
- `LazyAdapter` reads the payload's Stripe API version and imports only that version's generated model module

This gives us the important property we want:

- static analysis is broad
- runtime loading is narrow

## Runtime Validation Flow

The runtime pieces live in:

- `mountaineer_billing/type_helpers.py`
- `mountaineer_billing/stripe/types.py`

`LazyAdapter` keeps a registry from `(payload family, api_version)` to `(module path, symbol name)`.

When `validate_python(...)` runs:

1. We determine the Stripe API version from the explicit `api_version=` argument or from the injected `mountaineer_billing_api_version` discriminator field.
2. We import only the model module for that specific version.
3. We validate with that concrete Pydantic model.
4. We cache the loaded model class so repeated validations for the same version are cheap.

On serialization, `LazyAdapter` adds `mountaineer_billing_api_version` back into the JSON payload when needed so the value round-trips cleanly through storage.

## Why Generated Models Use `defer_build=True`

We do a bit of post-processing in `generate_stripe_models.py` that isn't done by the default code generation pipeline. Specifically the generated model modules are post-processed so they import `BaseModel`, `RootModel`, and `Field` from a local `_deferred.py` shim instead of directly from Pydantic.

That shim sets:

```python
ConfigDict(defer_build=True)
```

This lets us avoid eagerly building every nested validator graph inside that module during import. We still load the chosen version lazily, but we also keep the selected module's startup cost lower. We then defer until the lazy logic above.

## Schema Pruning Before Codegen

As an additional saver of the overall size of our generated code, we don't generate Python models from the entire Stripe OpenAPI schema.

Before `datamodel-code-generator` runs, `scripts/generate_stripe_models.py` calls `_prune_schema_for_codegen(...)`. That function:

- starts from the root schema objects we care about
- walks transitive `$ref` dependencies from those roots
- keeps only reachable `components.schemas`
- clears `paths`, because endpoint descriptions are not needed for payload validation

That keeps the generated code:

- smaller
- faster to import
- easier to regenerate
- easier to reason about during cross-version compatibility work
