# Set up prepaid credits

Sell 50 credits for $19.99 and charge one credit per generated item. A new
account starts at zero. Users can buy packs whenever they want and can
separately opt into automatic refills.

This walkthrough assumes a Mountaineer app with PostgreSQL, Iceaxe and
signed-in users. Follow [Getting Started](../README.md#getting-started)
through step 5. To try an unreleased version from a sibling checkout, use
`uv add --editable ../mountaineer-billing` at step 1. Keep the sample file
names or adjust the imports below.

## Define a credit pack

For a credit-only app, use these definitions for `CREDIT_PACK` and
`BILLING_PRODUCTS` in `myapp/enums.py`. Keep the imports, IDs and
`BILLING_METERED` from step 2 of Getting Started.

```python
CREDIT_PACK = LicensedProduct(
    id=ProductID.CREDIT_PACK,
    name="50 Credits",
    entitlements=[
        CountDownMeteredAllocation(
            asset=MeteredID.ITEM_GENERATION,
            quantity=50,  # Credits granted per pack
        ),
    ],
    prices=[
        Price(
            id=PriceID.DEFAULT,
            currency="USD",
            cost=1999,  # Stripe charges $19.99 (1,999 cents)
            frequency=PriceBillingInterval.ONETIME,
        ),
    ],
)

BILLING_PRODUCTS = [CREDIT_PACK]
```

## Prepare the database

For manual purchases, migrate the standard tables. If you're upgrading,
generate an Iceaxe migration for the new nullable JSON columns
`StripeObject.prepaid_terms` and `ResourceAccess.prepaid_units`. Apply it
before starting the updated server and workers. Existing rows can keep
both fields empty.

Only purchases started with `Prepaid.checkout()` have fixed terms. Older
checkouts and purchases made through `checkout_builder` still use the catalog.
Keep old product and meter IDs available. If you previously granted credits
in a custom webhook, back up the grants and usage, import the historical
Checkout sessions with `billing-sync down` and reconcile balances before
switching traffic. Rebuilding a customer replaces Stripe-backed grants.

To offer auto-refill, add these two classes to
`myapp/models.py` before generating your migration.

```python
class AutoRefill(billing_models.AutoRefill[MeteredID], TableBase): ...
class RefillPayment(billing_models.RefillPayment[MeteredID], TableBase): ...
```

Add both entries inside `BillingModels(...)` in `myapp/config.py`.

```python
AUTO_REFILL=models.AutoRefill,
REFILL_PAYMENT=models.RefillPayment,
```

Apply the migration using your app's usual Iceaxe workflow. Adding these
tables leaves refills **off** for every account.

## Connect Stripe in test mode

Run the [Stripe CLI](https://docs.stripe.com/webhooks#test-webhook) in a
separate terminal. Keep the listener running and adjust the port to match
your app.

```bash
stripe login
stripe listen --forward-to localhost:8000/external/billing/webhooks/stripe
```

Use a test key for the same Stripe account and the signing secret printed by
the listener. Set these in your server and worker environments alongside
your existing `API_SECRET_KEY`, `POSTGRES_HOST`, `POSTGRES_PORT`,
`POSTGRES_USER`, `POSTGRES_PASSWORD` and `POSTGRES_DB` settings. Keep the
secrets out of source control and browser code.

```bash
export STRIPE_API_KEY=sk_test_REPLACE_ME
export STRIPE_WEBHOOK_SECRET=whsec_REPLACE_ME
export MOUNTAINEER_BILLING_CONFIG=myapp.config:AppConfig
```

Preview the catalog, then sync it against your test database and Stripe
account. Review and confirm the changes when prompted. The second command
saves the Stripe price IDs in `ProductPrice`.

```bash
uv run billing-sync up --dry-run
uv run billing-sync up
```

For a deployed endpoint, register the HTTPS webhook URL in Stripe and use
that endpoint's signing secret. Allow Stripe to reach the route without an
app login. The billing router verifies the signature. Subscribe to these
events for the prepaid flows.

| Flow | Events |
| --- | --- |
| Purchase or card setup | `checkout.session.completed` |
| Delayed payment | `checkout.session.async_payment_succeeded` |
| Automatic refill | `payment_intent.succeeded`, `payment_intent.payment_failed`, `payment_intent.canceled` |

## Run the billing workflows

The webhook saves the signed event. Waymark workers fetch any missing line
items and verify the customer, account, payment, price, currency and quantity.
A paid pack becomes a permanent `ResourceAccess` row. **Never grant credits
from a browser redirect.**

If you already run Waymark, import the two workflows in your worker module.
Otherwise create `myapp/workflows.py`.

```python
from mountaineer_billing.daemons import MaterializeSubscriptions, ReloadStripeObject
from myapp.config import AppConfig

config = AppConfig()
```

Use your PostgreSQL connection URL and share these settings between your
local app and workers. If either port is in use, pick a free port and update
all processes. Start the bridge and workers in separate terminals from the
project root.

```bash
export WAYMARK_DATABASE_URL=postgresql://user:password@localhost:5432/myapp
export WAYMARK_USER_MODULE=myapp.workflows
export WAYMARK_BRIDGE_GRPC_ADDR=127.0.0.1:24117
export WAYMARK_WORKER_GRPC_ADDR=127.0.0.1:24118

# Terminal 1
uv run waymark-bridge

# Terminal 2, with the same environment
uv run waymark-start-workers
```

See the [integration runner](../integration-runner/docker-compose.yml) for
a multi-container example.

## Show the balance

Put the following route examples together in `myapp/credits.py`. Take the
account from the login session. Keep the product, price and return URL on
the server. In production, replace `RETURN_URL` with your billing page.

```python
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from fastapi.responses import RedirectResponse
from iceaxe import DBConnection
from iceaxe.mountaineer import DatabaseDependencies
from mountaineer import CoreDependencies
from mountaineer_auth import AuthDependencies
from mountaineer_billing import (
    Prepaid, ResourceExhausted, StripeError, UsageAlreadyRecorded,
)

from myapp.config import AppConfig
from myapp.enums import CREDIT_PACK, MeteredID
from myapp.models import User

router = APIRouter(prefix="/credits")
RETURN_URL = "http://localhost:8000/credits"
(price,) = CREDIT_PACK.prices
(allocation,) = CREDIT_PACK.entitlements


def current_account(
    config: AppConfig = Depends(CoreDependencies.get_config_with_type(AppConfig)),
    db: DBConnection = Depends(DatabaseDependencies.get_db_connection),
    user: User = Depends(AuthDependencies.require_valid_user),
) -> Prepaid:
    return Prepaid(config, db, user, MeteredID.ITEM_GENERATION)


Account = Annotated[Prepaid, Depends(current_account)]


@router.get("")
async def status(account: Account):
    refill = await account.refill_status()
    return {
        "balance": await account.balance(),
        "refill_enabled": bool(refill and refill.enabled),
        "threshold": refill.threshold if refill and refill.enabled else None,
        "pending": bool(refill and refill.pending_intent_id),
        "failed": bool(refill and refill.failed),
    }
```

## Buy a pack

Submit a form to `POST /credits/buy?purchase_id=<uuid>`. The browser follows the 303 redirect
to Stripe Checkout. On return, refresh `GET /credits` while the webhook and
worker finish. Buying a pack does not authorize future charges.

```python
@router.post("/buy")
async def buy(account: Account, purchase_id: UUID):
    try:
        url = await account.checkout(
            product_id=CREDIT_PACK.id,
            price_id=price.id,
            operation_id=purchase_id,
            success_url=RETURN_URL,
            cancel_url=RETURN_URL,
        )
    except StripeError as error:
        raise HTTPException(502, "Could not open Checkout.") from error
    return RedirectResponse(url, status_code=303)
```

Checkout accepts one positive-priced, one-time pack for the account's
meter. The server records the agreed price and units before returning the
URL. It also saves a copy in Stripe Checkout metadata so a fresh Stripe
import can recover the pack after a catalog change. Preserve this metadata
and back up the local mirror. A mismatch with the saved offer stops fulfillment.

## Charge for work

Try `POST /credits/generate?count=3&operation_id=<uuid>`. This example generates three unique
codes. Replace the list comprehension with the work your app performs.

Choose a fresh UUID for each generation request and reuse it for every
retry of that request. The [operation table](../README.md#retry-a-billing-action-safely)
prevents a second debit even if the first response was lost.

```python
@router.post("/generate")
async def generate(
    account: Account,
    operation_id: UUID,
    count: Annotated[int, Query(ge=1, le=50)] = 1,
):
    try:
        async with account.usage(minimum=count, operation_id=operation_id) as debit:
            codes = [uuid4().hex for _ in range(count)]
            charged = debit(len(codes))
    except UsageAlreadyRecorded:
        raise HTTPException(409, "This generation was already billed.")
    except ResourceExhausted:
        raise HTTPException(402, "Insufficient credits. Buy a pack to continue.")
    return {"codes": codes, "charged": charged}
```

`minimum` checks funds before any work starts. `debit` is synchronous and
records the actual number of units when the block exits successfully. Show
the 402 detail and a purchase button when funds run out.

Use a connection outside any existing transaction. Other spends for the
same user and meter wait until the block exits. Exceptions roll back writes
on that connection. For variable costs, see [partial charges and rollback
behavior](../README.md#prepaid-credits).

## Offer automatic refills (optional)

Show the price, pack size and threshold before sending the user to Stripe
to [save a card](https://docs.stripe.com/payments/checkout/save-and-reuse?payment-ui=stripe-hosted).
Send `{"threshold": 10}` as JSON to `POST /credits/refill`. The example uses
a single USD price in cents and accepts whole thresholds from 1 through 50.

```python
@router.post("/refill")
async def enable_refill(
    account: Account,
    threshold: Annotated[
        int, Body(embed=True, strict=True, ge=1, le=allocation.quantity)
    ],
):
    refill = await account.refill_status()
    if refill and (refill.enabled or refill.pending_intent_id):
        raise HTTPException(409, "Auto-refill is already active or processing.")

    dollars, cents = divmod(price.cost, 100)
    url = await account.setup_refill(
        product_id=CREDIT_PACK.id,
        price_id=price.id,
        threshold=threshold,
        terms=(
            f"Save my card and charge {price.currency} {dollars}.{cents:02d} "
            f"for {allocation.quantity} credits whenever my balance is below "
            f"{threshold}, including now. I can turn this off in billing settings."
        ),
        success_url=RETURN_URL,
        cancel_url=RETURN_URL,
    )
    return {"url": url}


@router.post("/refill/disable")
async def disable_refill(account: Account):
    await account.disable_refill()
    return {"refill_enabled": False}
```

Navigate the browser to the returned `url`. Only the latest completed setup
can activate refills through the verified webhook. **If the balance is
already below the threshold, activation can charge immediately.** To change
the threshold or card, disable refills and complete a fresh setup. A payment
already submitted can still settle.

## Mount the routes and test

Add the router alongside the billing webhook in your app startup code.
Use your app's normal protection against cross-site requests on the
authenticated POST routes.

```python
from myapp.credits import router as credits_router

controller.app.include_router(credits_router)
```

Start the app, sign in as a new user and use a
[Stripe test card](https://docs.stripe.com/testing) for both hosted flows.
A plain form works for buying a pack.

Render `{{ purchase_id }}` as a UUID once per purchase. Reuse it on retries
of that purchase so Checkout receives the same Stripe idempotency key.

```html
<form method="post" action="/credits/buy?purchase_id={{ purchase_id }}">
  <button type="submit">Buy 50 credits for $19.99</button>
</form>
```

For setup, call `startRefillSetup(10)` from your opt-in button, replacing 10
with the user's chosen threshold. Add your app's CSRF token to both requests
if required.

```javascript
async function startRefillSetup(threshold) {
  const response = await fetch("/credits/refill", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ threshold }),
  });
  if (!response.ok) throw new Error("Could not start refill setup.");
  const { url } = await response.json();
  window.location.assign(url);
}
```

Check `GET /credits` after each action.

| Action | Expected result |
| --- | --- |
| Generate one code before buying | HTTP 402, balance 0 |
| Buy one pack and wait for the worker | 50 credits, refills off |
| Complete card setup with threshold 10 | 50 credits, refills on |
| Generate 40 codes | 10 credits, no refill at exactly 10 |
| Generate one more code | 9 credits, then 59 when the refill succeeds |
| Disable refills and generate 50 codes | 9 credits, no new charge |

### Troubleshooting

- **Missing price mapping** — Run `billing-sync up` with the same config and
  database as the app. A dry run leaves the database unchanged.
- **Paid but still at zero** — Check webhook delivery and the signing secret,
  then look for the event in `StripeEvent`. If it's there, check the Waymark
  workers and the user's `ResourceAccess` rows.
- **Refill pending** — From a recovery job, run `await account.reconcile_refill()`.
  Recovery reuses the pending payment. It checks the customer, amount and
  currency against the authorization before confirming. If the user disabled
  refills, recovery cancels a payment still awaiting confirmation. Investigate
  a mismatch before retrying. Leave the pending ID in place.
- **Refill failed** — A decline or required authentication turns refills off.
  Offer a new card setup. After a temporary outage with no pending payment,
  `await account.check_refill()` can start a new charge for an enabled account
  below its threshold. Keep both recovery calls out of read-only routes.
