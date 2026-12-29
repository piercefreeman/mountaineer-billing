# Set up monthly subscriptions

Sell a Pro plan for $29.99 a month with 20 included item generations.
Subscribers can see how many items they have left, update a card or cancel
through Stripe. When they use all 20, generation stops until the next cycle.

This walkthrough assumes a Mountaineer app with PostgreSQL, Iceaxe and
signed-in users. Follow [Getting Started](../README.md#getting-started)
through step 5, using the catalog below in step 2. Apply your usual Iceaxe
migration for the standard tables.

## Define the Pro plan

In `myapp/enums.py`, keep the imports and ID classes from step 2. Replace
the product and meter definitions with this subscription-only catalog.

```python
PRO = LicensedProduct(
    id=ProductID.PRO,
    name="Pro",
    entitlements=[
        CountDownMeteredAllocation(
            asset=MeteredID.ITEM_GENERATION,
            quantity=20,  # Included generations per billing cycle
            trial_quantity=0,  # Reserve this meter for active subscribers
        ),
    ],
    prices=[
        Price(
            id=PriceID.DEFAULT,
            currency="USD",
            cost=2999,  # Stripe charges $29.99 (2,999 cents)
            frequency=PriceBillingInterval.MONTH,
        ),
    ],
)

BILLING_PRODUCTS = [PRO]
BILLING_METERED: dict[MeteredIDBase, MeteredDefinition] = {
    MeteredID.ITEM_GENERATION: MeteredDefinition(
        usage_rollup=RollupType.CURRENT_CYCLE,
    ),
}
```

`MONTH` sets Stripe's billing interval. `CURRENT_CYCLE` tells the app which
usage counts toward the limit. A subscriber who used 12 of 20 generations
has 8 left this cycle and starts the next one with 20. Each generation
consumes local quota without adding a charge to the invoice.

Set `trial_quantity` separately on each allocation. For a plan with
`quantity=20`, use `0` for active subscribers only, `3` for a smaller
trial allowance, or omit it to give trialing subscribers the same 20.
These values apply per subscribed unit. They do not start a Stripe trial.
One-time purchases always use `quantity`.

## Connect Stripe in test mode

Keep the [Stripe CLI](https://docs.stripe.com/webhooks#test-webhook)
listening in a separate terminal. Change the port if your app runs elsewhere.

```bash
stripe login
stripe listen --forward-to localhost:8000/external/billing/webhooks/stripe
```

Use a test key from the same Stripe account and the signing secret printed
by the listener. Set these alongside your app's database and auth settings.
Keep the secrets on the server.

```bash
export STRIPE_API_KEY=sk_test_REPLACE_ME
export STRIPE_WEBHOOK_SECRET=whsec_REPLACE_ME
export MOUNTAINEER_BILLING_CONFIG=myapp.config:AppConfig

uv run billing-sync up --dry-run
uv run billing-sync up
```

Review and confirm the changes. The second command saves the recurring
price ID in `ProductPrice`. [Start the billing workflows](Prepaid.md#run-the-billing-workflows)
with the same config. Both guides use the same webhook router and workers.

For deployment, register the HTTPS webhook endpoint and use its own signing
secret. Include these [subscription events](https://docs.stripe.com/billing/subscriptions/webhooks).

| What changes | Events |
| --- | --- |
| Checkout completes | `checkout.session.completed` |
| A subscription starts, renews, changes or ends | `customer.subscription.created`, `customer.subscription.updated`, `customer.subscription.deleted` |
| A subscription pauses or resumes | `customer.subscription.paused`, `customer.subscription.resumed` |
| An invoice succeeds or fails | `invoice.paid`, `invoice.payment_failed` |

In the [customer portal settings](https://docs.stripe.com/customer-management/configure-portal),
enable payment method updates and cancellation at the end of the billing
period. Set the default return URL to your billing page. The portal helper
uses this default. Configure the sandbox and live portal separately.

## Start Checkout

Put the route examples below in `myapp/subscriptions.py`. Keep the product,
price and return URL on the server. Replace the local URL with your billing
page in production.

This example allows one plan per customer. `any_subscription` returns the
first non-canceled subscription, which can be an expired signup. Exclude
both `canceled` and `incomplete_expired` when looking up the current plan
so a previous attempt cannot hide a later purchase.

```python
from contextlib import asynccontextmanager
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import RedirectResponse
from iceaxe import DBConnection, select
from iceaxe.mountaineer import DatabaseDependencies

from mountaineer import CoreDependencies
from mountaineer_auth import AuthDependencies

from mountaineer_billing import (
    BillingDependencies, CheckoutBuilder, StripeStatus, UsageAlreadyRecorded,
)
from myapp.config import AppConfig
from myapp.enums import MeteredID, PriceID, ProductID
from myapp.models import Subscription, User

router = APIRouter(prefix="/subscription")
RETURN_URL = "http://localhost:8000/subscription"
METER = MeteredID.ITEM_GENERATION
CurrentUser = Annotated[User, Depends(AuthDependencies.require_valid_user)]


async def current_plan(
    user: CurrentUser,
    db: DBConnection = Depends(DatabaseDependencies.get_db_connection),
) -> Subscription | None:
    plans = await db.exec(
        select(Subscription).where(
            Subscription.user_id == user.id,
            Subscription.stripe_status != StripeStatus.CANCELED,
            Subscription.stripe_status != StripeStatus.INCOMPLETE_EXPIRED,
        )
    )
    return plans[0] if plans else None


Plan = Annotated[Subscription | None, Depends(current_plan)]


@router.post("/subscribe")
async def subscribe(
    plan: Plan,
    purchase_id: UUID,
    build_checkout: CheckoutBuilder = Depends(BillingDependencies.checkout_builder),
):
    if plan:
        raise HTTPException(409, "Manage your existing subscription.")

    url = await build_checkout(
        operation_id=purchase_id,
        products=[(ProductID.PRO, PriceID.DEFAULT)],
        success_url=RETURN_URL,
        cancel_url=RETURN_URL,
    )
    return RedirectResponse(url, status_code=303)
```

Submitting a form to `POST /subscription/subscribe?purchase_id=<uuid>` opens hosted Checkout.
The recurring price selects subscription mode. The helper links a Stripe
customer to the signed-in user on their first purchase.

The local check only sees subscriptions already processed by the worker.
For a single-plan app, also configure Stripe to
[limit customers to one subscription](https://docs.stripe.com/payments/checkout/limit-subscriptions).
Never grant Pro access from the return URL. Refresh `GET /subscription`
after the webhook and worker update the local tables.

## Show access and remaining quota

This example checks for a matching entitlement. The Pro plan above has
one meter, so its zero trial allowance keeps access active-only. Giving
that meter a trial allowance also enables this route during the trial.
A past-due customer can still fix their payment method in the portal.

```python
def has_pro(
    plan: Plan,
    resources=Depends(BillingDependencies.get_user_resources),
) -> bool:
    if not plan or not plan.stripe_subscription_id:
        return False
    if plan.stripe_status not in (StripeStatus.ACTIVE, StripeStatus.TRIALING):
        return False
    return any(
        row.product_id == ProductID.PRO
        and row.stripe_subscription_id == plan.stripe_subscription_id
        for row in resources
    )


@router.get("")
async def status(
    plan: Plan,
    user: CurrentUser,
    active: bool = Depends(has_pro),
    allocation=Depends(BillingDependencies.get_user_allocation_metered),
    usage=Depends(BillingDependencies.get_user_metered_usage),
):
    remaining = max(0, allocation[METER].variable - usage[METER])
    return {
        "status": plan.stripe_status if plan else None,
        "period_end": plan.stripe_current_period_end if plan else None,
        "has_pro": active,
        "remaining": remaining if active else 0,
        "can_manage": bool(user.stripe_customer_id),
    }
```

For apps with multiple simultaneous subscriptions, match the product's
`ResourceAccess.stripe_subscription_id` to the customer's subscription
before selecting a plan.

## Spend one generation

Check access first, then capacity, then record one unit. Replace the code
generation below with your own work.

Choose a fresh UUID for each generation request and reuse it for every
retry of that request. The [operation table](../README.md#retry-a-billing-action-safely)
prevents a second debit even if the first response was lost.

```python
def require_pro(active: bool = Depends(has_pro)):
    if not active:
        raise HTTPException(403, "An active Pro subscription is required.")


@router.post(
    "/generate",
    dependencies=[
        Depends(require_pro),
        Depends(BillingDependencies.verify_capacity(METER, 1)),
    ],
)
async def generate(
    user: CurrentUser,
    operation_id: UUID,
    allocation=Depends(BillingDependencies.get_user_allocation_metered),
    config: AppConfig = Depends(CoreDependencies.get_config_with_type(AppConfig)),
):
    record = BillingDependencies.record_metered_usage(
        METER, 1, operation_id=operation_id
    )
    try:
        async with asynccontextmanager(record)(
            user=user, countdown_allocation=allocation, config=config, db_config=config
        ):
            return {"code": uuid4().hex}
    except UsageAlreadyRecorded:
        raise HTTPException(409, "This generation was already billed.")
```

If the action raises, the usage dependency rolls back its debit. Leave the
exception visible to the dependency. Returning an error as a normal result
commits the usage. The capacity check and debit are separate operations.
If the limit must be strict under concurrent requests, serialize the full
check and debit for each user and meter.

## Open the customer portal

Show **Manage billing** when `can_manage` is true. Create a fresh
[portal session](https://docs.stripe.com/customer-management/integrate-customer-portal)
on each click using the signed-in user's customer ID.

```python
@router.post("/manage")
async def manage(
    user: CurrentUser,
    config: AppConfig = Depends(CoreDependencies.get_config_with_type(AppConfig)),
):
    if not user.stripe_customer_id:
        raise HTTPException(404, "No billing account yet.")
    url = await BillingDependencies.edit_checkout_link(config=config, user=user)
    return RedirectResponse(url, status_code=303)
```

## Mount the routes and test

Add the router alongside the billing webhook in your app startup code.
`verify_capacity` raises `ResourceExhausted` before the route runs. This
app-wide handler turns that exception into a message the UI can display.

```python
from fastapi.responses import JSONResponse

from mountaineer_billing import ResourceExhausted
from myapp.subscriptions import router as subscriptions_router

controller.app.include_router(subscriptions_router)


@controller.app.exception_handler(ResourceExhausted)
async def quota_exhausted(request, exc):
    return JSONResponse(
        status_code=402,
        content={"detail": "Monthly limit reached. Try again next cycle."},
    )
```

Use your app's normal CSRF protection on all three POST routes. Render
the relevant form on the billing page.

Render `{{ purchase_id }}` as a UUID once per purchase. Reuse it on retries
of that purchase so Checkout receives the same Stripe idempotency key.

```html
<form method="post" action="/subscription/subscribe?purchase_id={{ purchase_id }}">
  <button type="submit">Subscribe to Pro for $29.99/month</button>
</form>

<form method="post" action="/subscription/manage">
  <button type="submit">Manage billing</button>
</form>
```

Sign in as a new user and pay with a [Stripe test card](https://docs.stripe.com/testing).
Use `POST /subscription/generate?operation_id=<uuid>` to spend a unit and `GET /subscription`
to check the result. Allow time for webhook delivery after billing changes.

| Action | Expected result |
| --- | --- |
| Call `POST /subscription/generate?operation_id=<uuid>` before subscribing | HTTP 403, 0 remaining |
| Complete Checkout | `active`, 20 remaining |
| Generate one item | 19 remaining |
| Replay that request with the same operation ID | HTTP 409, still 19 remaining |
| Generate 19 more, then try once more | HTTP 402 on the extra request, 0 remaining |
| Renew successfully | 20 remaining in the new cycle |
| Submit the subscribe form again | HTTP 409, no second Checkout session |
| Schedule cancellation in the portal | Access continues until the period ends |
| Let the subscription end | `has_pro` is false, generation returns HTTP 403 |

### Troubleshooting

- **Checkout cannot find the price** — Run `billing-sync up` against the
  same database and Stripe account as the app.
- **Paid but still blocked** — Check `StripeEvent` for the subscription
  event, then confirm the workers wrote `Subscription` and `ResourceAccess`
  rows with the same subscription ID. A completed Checkout alone is
  insufficient to determine access.
- **Usage carries over** — Verify `CURRENT_CYCLE` and the subscription's
  period start. Usage is stored by date. When testing renewals with a
  [Stripe test clock](https://docs.stripe.com/billing/testing/test-clocks),
  remember that the application's clock advances independently.
- **Portal fails to open** — Check the linked customer and save the default
  portal configuration and return URL in the same Stripe environment.
