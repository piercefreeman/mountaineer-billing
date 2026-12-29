# mountaineer-billing

This plugin provides common support for webapps that need to charge for services.

- [Set up monthly subscriptions](docs/Subscriptions.md) with a recurring
  price, included usage and a customer portal for managing the plan.
- [Set up prepaid credits](docs/Prepaid.md) with one-time packs,
  per-item charges and optional automatic refills.

## Getting Started

Your app owns the concrete database tables and config, while
`mountaineer-billing` provides mixins, dependencies, webhooks, and Stripe sync
logic. The examples below assume you are already using `mountaineer`,
`iceaxe`, and `mountaineer-auth`.

1. Install the package:

```bash
uv add mountaineer-billing
```

2. Define your billing IDs and local product catalog in `myapp/enums.py`.

```python
from mountaineer_billing import (
    CountDownMeteredAllocation,
    LicensedProduct,
    MeteredDefinition,
    MeteredIDBase,
    Price,
    PriceBillingInterval,
    PriceIDBase,
    ProductIDBase,
    RollupType,
)


class ProductID(ProductIDBase):
    PRO = "PRO"
    CREDIT_PACK = "CREDIT_PACK"


class PriceID(PriceIDBase):
    DEFAULT = "DEFAULT"


class MeteredID(MeteredIDBase):
    ITEM_GENERATION = "ITEM_GENERATION"


CREDIT_PACK = LicensedProduct(
    id=ProductID.CREDIT_PACK,
    name="50 Credits",
    entitlements=[
        CountDownMeteredAllocation(
            asset=MeteredID.ITEM_GENERATION,
            quantity=50,
        ),
    ],
    prices=[
        Price(
            id=PriceID.DEFAULT,
            cost=1999,
            frequency=PriceBillingInterval.ONETIME,
        )
    ],
)

BILLING_PRODUCTS = [
    LicensedProduct(
        id=ProductID.PRO,
        name="Pro",
        entitlements=[
            CountDownMeteredAllocation(
                asset=MeteredID.ITEM_GENERATION,
                quantity=20,
            ),
        ],
        prices=[
            Price(
                id=PriceID.DEFAULT,
                cost=2999,
                frequency=PriceBillingInterval.MONTH,
            )
        ],
    ),
    CREDIT_PACK,
]

BILLING_METERED: dict[MeteredIDBase, MeteredDefinition] = {
    MeteredID.ITEM_GENERATION: MeteredDefinition(
        usage_rollup=RollupType.AGGREGATE,
    ),
}
```

3. Add the tables in `myapp/models.py`. Your user model should mix in
   `UserBillingMixin`, and you should subclass each billing table so Iceaxe can
   manage them in your normal migration flow.

```python
from iceaxe import TableBase
from mountaineer_auth import models as auth_models

from mountaineer_billing import models as billing_models
from myapp.enums import MeteredID, PriceID, ProductID

# User additions
class User(billing_models.UserBillingMixin, auth_models.UserAuthMixin, TableBase): ...

# Regular table additions
class VerificationState(auth_models.VerificationState, TableBase): ...
class ProductPrice(billing_models.ProductPrice[ProductID, PriceID], TableBase): ...
class ResourceAccess(billing_models.ResourceAccess[ProductID], TableBase): ...
class Subscription(billing_models.Subscription, TableBase): ...
class MeteredUsage(billing_models.MeteredUsage[MeteredID], TableBase): ...
class UsageOperation(billing_models.UsageOperation[MeteredID], TableBase): ...
class Payment(billing_models.Payment, TableBase): ...
class CheckoutSession(billing_models.CheckoutSession, TableBase): ...
class StripeEvent(billing_models.StripeEvent, TableBase): ...
class StripeObject(billing_models.StripeObject, TableBase): ...
class BillingProjectionState(billing_models.BillingProjectionState, TableBase): ...
```

4. In `myapp/config.py`, point the auth and billing settings at your tables.

```python
from collections.abc import Mapping, Sequence

from iceaxe.mountaineer import DatabaseConfig
from mountaineer import ConfigBase
from mountaineer_auth import AuthConfig
from mountaineer_billing import (
    BillingConfig,
    BillingModels,
    MeteredDefinition,
    MeteredIDBase,
    ProductBase,
)

from myapp import enums, models


class AppConfig(ConfigBase, AuthConfig, BillingConfig, DatabaseConfig):
    AUTH_USER: type[models.User] = models.User
    AUTH_VERIFICATION_STATE: type[models.VerificationState] = models.VerificationState

    BILLING_MODELS: BillingModels = BillingModels(
        USER=models.User,
        PRODUCT_PRICE=models.ProductPrice,
        RESOURCE_ACCESS=models.ResourceAccess,
        SUBSCRIPTION=models.Subscription,
        METERED_USAGE=models.MeteredUsage,
        USAGE_OPERATION=models.UsageOperation,
        PAYMENT=models.Payment,
        CHECKOUT_SESSION=models.CheckoutSession,
        STRIPE_EVENT=models.StripeEvent,
        STRIPE_OBJECT=models.StripeObject,
        PROJECTION_STATE=models.BillingProjectionState,
    )
    BILLING_PRODUCTS: Sequence[ProductBase] = enums.BILLING_PRODUCTS
    BILLING_METERED: Mapping[MeteredIDBase, MeteredDefinition] = enums.BILLING_METERED
```

`BillingConfig` reads `STRIPE_API_KEY` and `STRIPE_WEBHOOK_SECRET` from the
environment. Initialize `AppConfig()` when your application starts.

5. Mount the webhook router:

```python
from mountaineer_billing.webhook import router as billing_router

controller.app.include_router(billing_router)
```

After that:

- Include these tables in your normal Iceaxe `createdb` / migration flow.
- [Run the billing workflows](docs/Prepaid.md#run-the-billing-workflows) so
  paid sessions turn into local access rows.
- In Stripe, configure a webhook for
  `/external/billing/webhooks/stripe` and set the resulting signing secret as
  `STRIPE_WEBHOOK_SECRET`.

6. Sync your billing catalog and local Stripe mirror:

```bash
# Preview catalog changes without writing to Stripe
billing-sync up --config myapp.config:AppConfig --dry-run

# Push local BILLING_PRODUCTS into Stripe and upsert local price mappings
billing-sync up --config myapp.config:AppConfig

# Mirror supported Stripe objects back into the local StripeObject table
billing-sync down --config myapp.config:AppConfig

# Queue projection rebuilds for all users with a Stripe customer ID
stripe-sync materialize --config myapp.config:AppConfig
```

If you prefer not to repeat the config path each time, set
`MOUNTAINEER_BILLING_CONFIG`:

```bash
export MOUNTAINEER_BILLING_CONFIG=myapp.config:AppConfig

billing-sync up --dry-run
billing-sync up
billing-sync down
stripe-sync materialize
```

### Upgrade existing billing tables

Before deploying the new app and workers, migrate your concrete Iceaxe
tables. Use your application's table names and backfill existing rows.

| Model | Column | PostgreSQL type | Backfill |
| --- | --- | --- | --- |
| `ProductPrice` | `is_current` | `boolean NOT NULL` | `true` |
| `ResourceAccess` | `is_trial` | `boolean NOT NULL` | `false` |
| `ResourceAccess` | `quota_renews_at` | `timestamptz` | `NULL` |

Pause old workers during the upgrade. Preview and sync the catalog with
`billing-sync up --dry-run` and `billing-sync up`. Run `billing-sync down`
to import historical prices, then `stripe-sync materialize` to rebuild
access and payments with the new workers. Wait for those jobs to finish
before serving purchases and quota checks. Keep the usage ledger intact.

Checkout needs exactly one current Stripe price per offer. If sync reports
multiple matches, resolve the duplicate active prices in Stripe and sync
again. Keep old mappings for replay. If a historical price lacks billing
metadata, restore its mapping from your records with `is_current=False`.

### Queue subscription rebuilds

`stripe-sync materialize` submits one Waymark workflow per linked user.
It keeps up to eight submissions in flight. A live counter shows attempted
submissions and estimates the time left to queue them. Redirected stderr
gets periodic lines instead of a spinner.

```text
✓ Queued 1,204 workflows in 12s
```

The command returns after Waymark acknowledges the submissions. Workers
finish the rebuilds independently. A failed submission prints a warning
with the affected user and customer IDs. The remaining users still get
queued, and the final line shows how many submissions failed.

## Integration Runner

For a simple headful checkout walkthrough, the repo now includes an
`integration-runner` CLI. It boots a small Mountaineer-backed demo config,
resets and recreates the local billing schema, syncs the demo catalog to Stripe
test mode, opens a fresh Stripe Checkout session through `mountaineer-billing`,
fills a test card in headful Chromium, and records a video of the run.

Start the local integration stack:

```bash
./integration-runner/scripts/start-stripe-webhooks.sh
```

Set a Stripe test secret key in `integration-runner/.env` first. The helper
starts `postgres`, `daemon`, and `app-server`, fetches the Stripe webhook
signing secret with `stripe listen --print-secret`, writes
`STRIPE_WEBHOOK_SECRET` back into `integration-runner/.env`, recreates
`app-server` so it reloads the updated environment, and then attaches the live
listener.

If you want to run the steps manually instead:

```bash
docker compose -f integration-runner/docker-compose.yml up -d --wait postgres daemon app-server
docker compose -f integration-runner/docker-compose.yml run --rm --no-deps stripe-cli listen \
  --api-key "$(awk -F= '/^STRIPE_API_KEY=/{print $2}' integration-runner/.env)" \
  --forward-to http://app-server:8000/external/billing/webhooks/stripe \
  --print-secret --skip-update
# Write the printed whsec_... value into integration-runner/.env as STRIPE_WEBHOOK_SECRET.
docker compose -f integration-runner/docker-compose.yml up -d --wait --force-recreate --no-deps app-server
docker compose -f integration-runner/docker-compose.yml --profile stripe up stripe-cli
docker compose -f integration-runner/docker-compose.yml --profile runner up -d runner
docker compose -f integration-runner/docker-compose.yml exec runner /workspace/integration-runner/scripts/run-runner.sh
```

The runner config lives in `integration-runner/integration_runner/config.py`.
`STRIPE_API_KEY` must start with `sk_test_`; live keys are rejected at config
validation time. By default the runner uses the PostgreSQL settings exposed by
`integration-runner/docker-compose.yml`, clears the public schema on startup,
creates or reuses `checkout-runner@example.com`, syncs the demo products to
Stripe, types Stripe's standard `4242` test card, and saves video output under
`artifacts/integration-runner/videos`. The Docker stack also exposes an
`app-server` service for webhook processing and a `daemon` service for the
Waymark-backed billing workflows. The daemon can also expose the embedded
Waymark webapp on `localhost:24119` by setting `WAYMARK_WEBAPP_ENABLED=true`.
If you want to change the product, URLs, card
data, browser behavior, or database settings, override the
`INTEGRATION_RUNNER_*` and `POSTGRES_*` environment variables exposed by that
config.

## Using Billing

Once your catalog is synced and Stripe is sending webhooks to
`/external/billing/webhooks/stripe`, you can treat billing as a local runtime
problem instead of a Stripe API problem.

The usual flow looks like this:

1. Start checkout for a plan or one-time pack.
2. Let the webhook pipeline materialize the user's local billing state.
3. Read local billing projections to decide what the user can access.
4. Gate metered actions with `verify_capacity(...)`.
5. Record successful usage with `record_metered_usage(...)`.

For a complete [subscription example](docs/Subscriptions.md), follow a
customer from Checkout through renewal and cancellation.

### Start the checkout flow

`BillingDependencies.checkout_builder` returns a helper that creates a Stripe
checkout session for one or more `(product_id, price_id)` pairs from your local
catalog.

```python
from uuid import UUID

from fastapi import APIRouter, Depends
from mountaineer_billing import BillingDependencies, CheckoutBuilder
from pydantic import BaseModel

from myapp.enums import PriceID, ProductID

router = APIRouter()


class StartCheckoutRequest(BaseModel):
    purchase_id: UUID
    product_id: ProductID
    price_id: PriceID = PriceID.DEFAULT


@router.post("/billing/checkout")
async def start_checkout(
    request: StartCheckoutRequest,
    build_checkout: CheckoutBuilder = Depends(BillingDependencies.checkout_builder),
) -> dict[str, str]:
    checkout_url = await build_checkout(
        operation_id=request.purchase_id,
        products=[(request.product_id, request.price_id)],
        success_url="https://myapp.com/billing/success",
        cancel_url="https://myapp.com/billing",
        allow_promotion_codes=True,
    )
    return {"checkout_url": checkout_url}
```

Generate `purchase_id` once per purchase and reuse it with identical parameters
on retries. The helper scopes the [Stripe idempotency key](https://docs.stripe.com/api/idempotent_requests)
to the signed-in user. Stripe can prune keys after 24 hours. Check existing
purchases before retrying an older checkout.

If the current user does not yet have a `stripe_customer_id`,
`checkout_builder` will create the Stripe customer before it creates the
checkout session.

### Read local billing state

Most product code needs to verify users against the version of their subscription that they have, which lets you
gate features behind their plan.

```python
from mountaineer import Depends
from mountaineer_billing import BillingDependencies, ResourceAccess, Subscription

from myapp.enums import ProductID


async def billing_summary(
    resources: list[ResourceAccess] = Depends(BillingDependencies.get_user_resources),
    subscription: Subscription | None = Depends(
        BillingDependencies.any_subscription
    ),
) -> dict[str, bool]:
    has_pro = any(resource.product_id == ProductID.PRO for resource in resources)

    return {
        "has_pro": has_pro,
        "has_subscription": subscription is not None,
    }
```

### Prepaid credits

See the [step-by-step guide](docs/Prepaid.md) for authenticated routes,
Stripe test mode and expected balances after each action.

Use `Prepaid` for work whose final cost is measured after it runs. Pick an
integer unit and convert your costs into those units in the application.
The balance starts at zero and excludes subscription quota.

To sell one pack, return the hosted URL from an authenticated action.
Reuse the same purchase UUID when retrying a request.

```python
from mountaineer_billing import Prepaid

credits = Prepaid(config, db_connection, user, MeteredID.ITEM_GENERATION)
url = await credits.checkout(
    product_id=ProductID.CREDIT_PACK,
    price_id=PriceID.DEFAULT,
    operation_id=purchase_id,
    success_url="https://example.com/billing?returned=1",
    cancel_url="https://example.com/billing",
)
```

The signed webhook and Waymark workers grant the units once payment is
verified. Refresh `await credits.balance()` after Checkout. Changing the
catalog later leaves the purchased units intact.

To spend credits, check the balance and record the actual cost after work.

```python
from mountaineer_billing import Prepaid, ResourceExhausted, UsageAlreadyRecorded

credits = Prepaid(config, db_connection, user, MeteredID.ITEM_GENERATION)
remaining = await credits.balance()

try:
    async with credits.usage(minimum=1, operation_id=job.id) as debit:
        items = await generate_items()
        charged = debit(len(items))
except UsageAlreadyRecorded:
    # Return the saved result for this job.
    ...
except ResourceExhausted:
    # Ask the user to purchase a pack before starting more work.
    ...
```

Use a dedicated connection outside any existing transaction. The context
serializes spending for the same user and meter until the transaction exits.
An exception rolls back the debit and any other writes on that connection.
By default, an oversized debit raises `ResourceExhausted`. Set
`cap_at_balance=True` to accept a partial final charge. Use the returned
unit count to account for the difference.

Use this API consistently for a prepaid meter. It counts only permanent
grants, settled refills and usage with `is_perpetual=True`.
Rebuilding a customer's Stripe projection preserves local
grants that have neither a Stripe price ID nor a subscription ID.

#### Optional card refills

Refills are off by default. To support them, add two concrete tables and
pass them to `BillingModels` as `AUTO_REFILL` and `REFILL_PAYMENT`.

```python
class AutoRefill(billing_models.AutoRefill[MeteredID], TableBase): ...
class RefillPayment(billing_models.RefillPayment[MeteredID], TableBase): ...
```

From an authenticated action, offer the user a one-time licensed product
with a single entitlement for this meter. Build the consent text on the
server from the selected price, quantity and threshold. Redirect to the
returned URL for card setup.

```python
url = await credits.setup_refill(
    product_id=ProductID.CREDIT_PACK,
    price_id=PriceID.DEFAULT,
    threshold=10,
    terms=(
        "Save my card and charge $19.99 for 50 items whenever my balance "
        "falls below 10 items, including now if already below 10. "
        "I can turn this off in billing settings."
    ),
    success_url="https://example.com/billing?setup={CHECKOUT_SESSION_ID}",
    cancel_url="https://example.com/billing",
)
```

Send `checkout.session.completed`, `checkout.session.async_payment_succeeded`,
`payment_intent.succeeded`, `payment_intent.payment_failed` and
`payment_intent.canceled` to the existing signed webhook endpoint. Only the
latest verified setup can enable charges. The threshold is an integer from
one through the pack quantity. The agreed amount, currency and quantity
stay fixed until the user disables refills and completes a new setup.

The library checks the balance at activation and after a committed debit.
A balance strictly below the threshold triggers one pack. A decline or
required card authentication turns refills off. Use these methods on the
same `Prepaid` instance in authenticated actions or background jobs.

- `await credits.refill_status()` returns the authorization or `None`.
  Send only the display fields your UI needs. Keep payment identifiers private.
- `await credits.disable_refill()` stops future charges and invalidates setup
  links. A payment already submitted can still settle.
- `await credits.reconcile_refill()` recovers a pending payment by its saved
  Stripe ID after an interruption. It can retry confirmation of the same
  intent while enabled. Run it from a recovery job or an explicit user action.
- `await credits.check_refill()` checks the current balance again, for example
  after a temporary Stripe outage. It skips disabled and pending accounts.

### Gate and bill metered actions

This simple example counts every successful request. For work that can be
redelivered, use the [keyed worker example](#retry-a-billing-action-safely)
or the [subscription route](docs/Subscriptions.md#spend-one-generation).

1. Reject the request if the user is already out of capacity.
2. Record the usage as part of the same action.
3. Let the dependency roll back the usage record if the action body fails. This will happen automatically if you use the record_metered_usage helper.

```python
from fastapi import APIRouter, Depends
from mountaineer_billing import BillingDependencies
from pydantic import BaseModel

from myapp.enums import MeteredID


class GenerateItemRequest(BaseModel):
    prompt: str


router = APIRouter()


@router.post("/generate")
async def generate_item(
    request: GenerateItemRequest,
    _: bool = Depends(
        BillingDependencies.verify_capacity(
            MeteredID.ITEM_GENERATION,
            1,
        )
    ),
    __: bool = Depends(
        BillingDependencies.record_metered_usage(
            MeteredID.ITEM_GENERATION,
            1,
        )
    ),
) -> str:
    return await actually_generate_item(request.prompt)
```

### Retry a billing action safely

Give each billable operation a UUID **before** enqueueing the job. Reuse
that ID on every delivery. For a job with multiple billable steps, persist
a separate ID for each step. Pass it to `Prepaid.usage` or build the
`record_metered_usage` dependency at execution time as shown below.

Include the `UsageOperation` table and `USAGE_OPERATION` setting from
[Getting Started](#getting-started) and apply the migration before deploying
keyed workers. The unique account, meter and operation ID are saved in the
same transaction as the debit. A rollback allows a retry. A committed key
raises `UsageAlreadyRecorded` before the work runs again, even on a later
billing date. Keep the table with the usage ledger during restores.

This example records one completed action against a subscription after the
worker has loaded the user and verified capacity.

```python
from contextlib import asynccontextmanager
from uuid import UUID

from mountaineer_billing import BillingDependencies, UsageAlreadyRecorded
from myapp.enums import MeteredID


async def bill_completed_job(config, db, user, job_id: UUID):
    resources = await BillingDependencies.get_user_resources(config, db, user)
    allocation = BillingDependencies.get_user_allocation_metered(config, resources)
    record = BillingDependencies.record_metered_usage(
        MeteredID.ITEM_GENERATION, 1, operation_id=job_id
    )
    try:
        async with asynccontextmanager(record)(
            user=user, countdown_allocation=allocation, config=config, db_config=config
        ):
            pass
    except UsageAlreadyRecorded:
        return  # The previous attempt committed. Acknowledge this delivery.
```

The library stores the debit marker. Your app owns any result it needs to
return on a replay. Calls without an operation ID count separately. A Stripe
payment ID protects a single payment and cannot identify a retried job.

### Use hosted pricing tables or buy buttons

Every checkout flow in `mountaineer-billing` assumes you already have a local
user and want to attach Stripe billing to that user. If you're using Stripe
pricing tables or buy buttons, inject a customer session client secret with
`BillingDependencies.customer_session_authorization(...)`:

```python
from mountaineer import Depends
from mountaineer_billing import BillingDependencies


async def render_pricing_page(
    customer_session_client_secret: str = Depends(
        BillingDependencies.customer_session_authorization(["pricing_table"])
    ),
):
    return {
        "customer_session_client_secret": customer_session_client_secret,
    }
```

Then pass that secret into the frontend component:

```tsx
const PricingPage = (serverState: ServerState) => {
  return (
    <stripe-pricing-table
      pricing-table-id="{{PRICING_TABLE_ID}}"
      publishable-key="{{PUBLISHABLE_KEY}}"
      customer-session-client-secret={
        serverState.customer_session_client_secret
      }
    >
    </stripe-pricing-table>
  );
}
```

## Testing Your Checkout

While running in development mode, it's often necessary to receive Stripe webhook callbacks. Their CLI makes this pretty simple. Just login and point it at your local development server:

```bash
stripe login
```

```bash
stripe listen --forward-to localhost:5006/external/billing/webhooks/stripe
```

Make sure the webhook signing secret it gives you is the same as the one specified in your `.env` file.

While you're in test mode (and pointed to your stripe `test` environment), you should use [fake card numbers](https://docs.stripe.com/testing):

```
Card Number: 4242 4242 4242 4242
Expiration: Any future date
CVC: Any 3 digits
```

## Development

Run `make test` with Docker running. It starts a dedicated Postgres database,
runs pytest, reports uncovered lines, and removes the test database. CI uses
the same command and requires 100% line coverage of `mountaineer_billing`
on each supported Python version. The report excludes tests and generated
Stripe schemas. It includes the Stripe adapters and CLI.

### Stripe schema generation

Stripe often bumps the version of their API to include additional data or restructure fields. Each project is versioned to a particular number and you can bump this to `latest` whenever you please. To support multiple versions of the API concurrently within `mountaineer-billing`, we compile their official OpenAPI schema into pydantic models that can be tested for cross-version compatibility. The goal is to keep our own logic the same across different versions and push the responsibility of validating this into the type definitions themselves.

Use the standalone `uv` script in `scripts/` to clone Stripe's public OpenAPI repo history, deduplicate schema revisions by `info.version`, and generate versioned Pydantic packages under `mountaineer_billing/stripe/`. For now we limit ourselves to API definitions after 2023. Ones before had quite a bit of churn.

See [Stripe types](docs/Static-Analysis.md) for the rationale behind the generated typing layer, including why static type checking sees all Stripe versions while runtime validation stays lazy, and why we prune Stripe's full OpenAPI schema down to the object families we actually use.

```bash
uv run scripts/generate_stripe_models.py
```

You can also limit generation to a single Stripe API version while testing:

```bash
uv run scripts/generate_stripe_models.py --api-version 2026-03-25.dahlia
```

If you are regenerating repeatedly against an existing local checkout, skip the `git fetch` step:

```bash
uv run scripts/generate_stripe_models.py --no-fetch
```
