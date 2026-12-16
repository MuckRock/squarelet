---
name: payments
description: How to change, test and QA billing code in Squarelet - plans, prices, subscriptions, invoices, entitlements, webhooks and anything that calls Stripe. Use before touching squarelet/organizations/models/payment.py, querysets.py, plan_mapping.py, payments/, the webhook handlers in organizations/tasks.py, or the Stripe sandbox tests.
---

# Working on payments

Read @docs/contributors/billing.md first. It explains the model (Plan, PlanPrice,
Subscription, SubscriptionItem), why each piece is shaped the way it is, and the
gotchas. This skill covers what AGENTS.md doesn't: how to work on that code
safely.

A billing bug charges a real customer the wrong amount, or gives away access.
Stripe state can't be rolled back with the database. Go slower here than
elsewhere.

## Before writing code

- Purchases go through `SubscriptionItem.objects.start` and
  `resolve_purchase`; changes go through `Subscription.stripe_modify`.
- Always call Stripe through `get_payment_provider()`, never `stripe.*`
  directly. The provider pins the API version (`CURRENT_API_VERSION` in
  `payments/providers/stripe_modern.py`) and turns Stripe errors into ours.
  Read Stripe's docs for that version: fields move between versions
  (`current_period_end` lives on the subscription items).
- Prices are immutable. To change what something costs, add a `PlanPrice` and
  deactivate the old one.
- Decide who pays when: card payers are invoiced at once (`always_invoice`),
  invoiced organizations differ (`Subscription.proration_behavior`). A change
  that adds or removes a line affects both.

## Tests a payments change needs

- **Unit tests** mock Stripe, usually by patching
  `squarelet.organizations.models.payment.get_payment_provider`. Use the
  factories in `squarelet/organizations/tests/factories.py`, and reuse the
  plans the migrations seed instead of creating a plan with the same slug.
  A duplicate gets a `-2` slug and the test quietly reads the wrong row.
- **Break the rule on purpose.** Flip the condition or drop the Stripe call
  you added, and check a test fails. Tests that only check nothing raises
  usually survive.
- **Sandbox tests** (below) whenever you change what we send to Stripe or
  read back from it. Mocks have hidden real bugs here: the unit suite stayed
  green while `stripe_item_id` was never written.
- **Webhook handlers** are tested in `organizations/tests/test_tasks.py`, one
  class per handler. Sandbox tests don't receive webhooks, so anything that
  depends on one needs a handler test too.
- **Data migrations** are tested in `organizations/tests/test_migrations.py`:
  roll back to the migration before, build the rows, roll forward, assert.
  Copy an existing class.

Run the full suite with `--create-db`: a reused test database can lack rows
the data migrations seed, which changes results without raising errors.

## Stripe sandbox tests

`squarelet/organizations/tests/test_stripe_sandbox.py` drives the app's real
code against a real Stripe sandbox and reads Stripe's state back.

- Setup: create a sandbox in the Stripe dashboard and put its secret key in
  `.envs/.local/.django` as `STRIPE_SANDBOX_SECRET_KEY`. The tests refuse a
  live key.
- They are marked `stripe`, which `pytest.ini` deselects; run them with
  `inv test-stripe` (add `--path ...::TestClass` for one class).
- Use the helpers at the top of the file: `paid_plan`/`priced_plan` make a
  uniquely named plan with a real Stripe price, `with_card` gives an
  organization a customer with a test card and email, and `start` adds a line
  through the app. They register what they create with the `sandbox` fixture,
  which deletes or archives it afterwards. Create Stripe objects any other way
  and you clean them up yourself.
- Name things uniquely. Stripe objects outlive the test run, and a reused name
  can pick up a price an earlier run created at a different amount.
- Assert on what Stripe holds (`stripe.Invoice.list`, `stripe.Subscription.
  retrieve`), not on what we meant to send.
- Stripe sometimes behaves differently from what the docs suggest. Run the test
  against the old code too: it should fail there for the reason you expect.
  For example, an invoice for a `send_invoice` subscription is created as a
  draft and finalized about an hour later, not straight away.

## Running it locally

- Local Stripe keys go in `.envs/.local/.django`: `STRIPE_PUB_KEY`,
  `STRIPE_SECRET_KEY`, `STRIPE_WEBHOOK_SECRET`. Use test-mode keys only.
- Webhook handlers run as Celery tasks, so the worker must be running
  (`inv up`).
- Stripe can't reach `dev.squarelet.com`. To get webhooks locally, use the
  Stripe CLI and set `STRIPE_WEBHOOK_SECRET` to the `whsec_...` value it
  prints:

  ```
  stripe listen --skip-verify \
    --forward-to https://dev.squarelet.com/organizations/~stripe_webhook/
  ```
- Test cards: `4242 4242 4242 4242` succeeds, `4000 0027 6000 3184` always
  asks for 3D Secure, `4000 0000 0000 0341` attaches but fails when charged.
  Any future expiry and any CVC.

## Review apps and QA

- Each review app registers its own Stripe webhook endpoint when it deploys
  (`postdeploy.sh`) and removes it when destroyed (`predestroy.sh`). Review
  apps start from a copy of the staging database and inherit staging's
  test-mode Stripe keys.
- A payments PR's **What to check** covers the purchase or change, what the
  customer sees, and what Stripe ends up holding.
- A change to how billing behaves also changes the docs. Update
  `docs/contributors/billing.md` in the same PR, and note any help center or
  staff guide pages that need updating once it ships.

## When something looks wrong

- `manage.py audit_subscriptions --org <slug>` reports where Squarelet and
  Stripe disagree. It only reads. Start there.
- The fixes (`sync_subscriptions`, `backfill_stripe_item_ids`) take
  `--dry-run`; run that first.
- Read Stripe's side in the dashboard (Developers → Events, and the
  customer's page) before assuming which side is wrong.

---

_Written with the help of Claude AI._
