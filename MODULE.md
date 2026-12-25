# stapel-billing — MODULE.md

Agent-facing map of this module: what it provides, its fork-free extension points, and
anti-patterns. Use it to classify a desired change as **app-layer override via an
extension point** vs **upstream contribution** (see `docs/stdlib-contribution-pipeline.md`
and system-design.md §8.6 in the Stapel monorepo). Stapel modules never import each
other; all cross-module communication goes through `stapel-core` (comm bus, signals,
registries). Everything below is verifiable against the code in this repo.

- Package: `stapel-billing` (PyPI), Python package `stapel_billing`, Django app label `billing`.
- Depends on `stapel-core` only (plus DRF, drf-spectacular; `stripe` SDK is optional at runtime).

## What this module provides

| Area | Contents |
|---|---|
| Models (`models.py`) | `Wallet` (one per user; `balance` = maintained **cache** of the live lots), `CreditLot` (`source`, `credits_initial`/`credits_remaining`, `expires_at`, `granting_transaction`), `CreditHold` (a reservation: `credits`, `status`, `idempotency_key` unique per wallet, `expires_at`) + `HoldAllocation` (which lot each held credit came from), `Transaction` (immutable ledger: `credits_delta`, `balance_after`, `amount_cents`, `lot`, JSON `metadata`), `Subscription` (one per user, Stripe-backed; provider customer/subscription ids unique when set), `StripeWebhookEvent` (webhook idempotency log, `stripe_event_id` unique), `ProviderGrant` (one grant per provider *object* — `(provider, scope, external_id)` unique; since 0.11.0 also scopes `clawback` per refund event and `plan_bundle` per (wallet, plan, period) under `provider="local"`; `refund_fact` per announced refund), `CreditDebt` (credits owed — `credits_outstanding`, `reason` `partial_debit`/`clawback`, `settled_at`; collected oldest-first by the next `credit()`), `PendingSubscriptionPeriod` (a billing period that arrived before the subscription it belongs to) |
| Services (`services.py`) | `credit()` / `debit()` (row-locked wallet ops writing ledger rows; `credit` requires `source` and takes `expires_at`, `debit` walks lots expiring-first and supports `idempotency_key`, raising `InsufficientCreditsError`), `hold()` / `capture()` / `release()` (reservations), `can_afford()` (read-only pre-flight — no lock, no rows), `grant_plan_bundle()` + `plan_bundle_entitlements()` (plan bundles no payment provider sells), `open_debts()` / `outstanding_debt()`, `claw_back_grant()`, `reconcile_wallet_balances()`, `get_provider()`, `create_checkout_session()`, `create_customer_portal()`, `cancel_provider_subscription()`, `verify_stripe_signature()`, `claim_provider_object()` (one grant per provider object), webhook handlers (`handle_checkout_completed`, `handle_invoice_paid`, `handle_subscription_updated`, `handle_subscription_deleted`, `handle_charge_refunded`, `handle_dispute_created`, `handle_credit_note_created`) |
| HTTP API (`urls.py`, `views.py`) | `wallet` (GET/PATCH), `wallet/transactions`, `products` (public catalog), `checkout`, `portal`, `subscription`, `subscription/cancel`, `webhooks/stripe`, `internal/debit` (service-to-service, `IsServiceRequest \| IsStaffUser`); every wallet/checkout/portal/subscription view denies anonymous (guest) sessions — `GuestDeniedMixin`, `stapel_anonymous_access = ANONYMOUS_DENIED` — while `products` and `webhooks/stripe` are declared `ANONYMOUS_ALLOWED` |
| Catalog (`catalog.py`) | `CreditPackage` / `PlanCatalogEntry` frozen dataclasses (`PlanCatalogEntry.entitlements: dict[str, int \| bool]` — feature switches / ceilings per plan); `CREDIT_PACKAGES`, `PLANS`, `CREDIT_PACKAGES_BY_SLUG`, `PLANS_BY_SLUG` are lazy views that re-read `STAPEL_BILLING` on every access |
| Entitlements (`entitlements.py`) | comm Functions `billing.check_entitlement` / `billing.debit` / `billing.credit` / `billing.can_afford` / `billing.hold` / `billing.capture` / `billing.release` (see "Events & functions" below); denial-reason constants `REASON_*` |
| Workers (`tasks.py`) | `expire_credit_lots` (hourly), `expire_holds` (hourly), `reconcile_wallets` (daily), `grant_plan_bundles` (daily, since 0.11.0); `get_billing_beat_schedule()` — the host composes the beat schedule explicitly. Plain callables first, Celery tasks second (cron works too). System checks `stapel_billing.W105` (expiry/holds/reconcile unscheduled) and `W106` (the default plan bundles credits with no grant worker) |
| Providers (`providers/`) | `PaymentProvider` ABC (`providers/base.py`), `StripeProvider` default implementation (`providers/stripe.py`, lazy credentials; refuses with `ProviderNotConfiguredError` when unconfigured, dev placeholder URLs only under `ALLOW_UNCONFIGURED_PAYMENT_PROVIDER`); `PAYMENT_PROVIDER = None` = no credit-purchase provider at all (`CreditPurchasesDisabled`, see **A host that sells no credits**) |
| GDPR (`gdpr.py`, `apps.py`) | `BillingGDPRProvider` (section `"billing"`), registered with `stapel_core.gdpr.gdpr_registry` in `AppConfig.ready()`; export + delete (Stripe IDs cleared, wallet anonymised, ledger retained) |
| Reference payments (`payments.py`, since 0.26.0) | `Payment` + `PaymentItem` (+ `PaymentItemFacet`, `PaymentStatusChange`, `PaymentRefund`, journal `PaymentProviderEvent`): one provider payment for N host-owned references, quoted server-side, per-scope merchant, state machine on measured provider objects, `needs_review` for contradictions. Built-in provider `mock` (prototype posture); real providers are adapter distributions (`stapel-billing-<name>`) that register through `providers/registry.py`. See **Reference payments** and **Provider registry** below |
| Public API (`__init__.py`, PEP 562 lazy) | the service primitives (`credit`, `debit`, `can_afford`, `hold`, `capture`, `release`, `grant_plan_bundle`, `claw_back_grant`, `get_provider`), their result types (`DebitResult`, `Affordability`, `ClawbackResult`), the exceptions (`InsufficientCreditsError`, `HoldNotFoundError`, `HoldStateError`, `HoldKeyResolvedError`), the comm Function names (`CHECK_ENTITLEMENT`, `DEBIT`, `CAN_AFFORD`, `HOLD`, `CAPTURE`, `RELEASE`), `check_entitlement`, `billing_settings`, `PaymentProvider`, `get_stripe_handler` / `stripe_handlers` |

Money is always in **minor units** (`price_cents`, `amount_cents` — integers); wallet
credits are **integers, never fractional**.

## Wallet = lots (since 0.8.0)

A wallet is **a set of `CreditLot` rows**, not one integer. Every credit enters as a
lot that remembers where it came from (`source`) and when it dies (`expires_at`,
`NULL` = never):

| Grant | `source` | `expires_at` |
|---|---|---|
| Package purchase (`handle_checkout_completed`) | `purchase` | `NULL` — bought with a card, does not evaporate |
| Plan bundle at checkout / on renewal (`handle_invoice_paid`) | `subscription` | the period end that paid for it |
| Anything a host grants | `grant` / `adjustment` | the host's call |
| Credits handed back by `release()` / a short `capture()` | `hold_release` | **the expiry of the lot it came from** |

`credit()` therefore *requires* `source` (the 0.8.0 breaking change): a lot that
cannot say where it came from cannot be reasoned about later.

**Consumption order** — `debit()` and `hold()` walk
`order_by(F("expires_at").asc(nulls_last=True), "created_at", "id")`: expiring-soonest
first, non-expiring last. Credits die used, not unused. `Transaction.lot` names the lot
when exactly one was touched; the per-lot split is always on
`Transaction.metadata["lots"]`.

**`Wallet.balance` is a maintained cache**, not the truth — the truth is
`SUM(credit_lot.credits_remaining)` over live lots. It is recomputed from the lots
inside the same `select_for_update()` block as every mutation, so read paths (API
responses, entitlement checks, host pre-flights) keep the cheap scalar they already
expect. `services.reconcile_wallet_balances()` (daily, via the beat schedule) reports
— never repairs — any wallet where the two disagree.

**Expiry** — `expire_credit_lots` zeroes lots past `expires_at` and writes one
`TransactionType.EXPIRATION` row each. Every wallet operation also sweeps the wallet it
locks, so a ledger row can never record a `balance_after` that includes dead credits.
An unscheduled expiry is a silent-retention bug, so `stapel_billing.W105` warns when a
beat-driven host has no entry for it.

### Hold lifecycle

`hold()` → `capture()` / `release()` is the pre-flight form of a charge, for work whose
real cost is known only afterwards (an LLM call, a transcription of unknown length).

```
hold(credits=15, idempotency_key=...)      # lots decremented NOW; no ledger row yet
   ├── capture(actual_credits=12)          # ledger row -12; the extra 3 go back to
   │                                       # their own lots, original expiry intact
   ├── capture(actual_credits=18)          # takes 3 more from the live lots;
   │                                       # may raise InsufficientCreditsError
   ├── release()                           # all 15 go back, expiry preserved
   └── expire_holds (expires_at passed)    # same as release, recorded as `expired`
```

* A hold is a **real withdrawal**, not an overlay. `balance` is always "spendable now",
  so a caller never computes `balance - sum(open holds)` — an aggregate two concurrent
  requests would both read before either wrote.
* **No ledger row is written by `hold()` or `release()`**: nothing was billed. The
  charge appears at `capture()`. Consequence: `balance_after` is the spendable balance
  at that moment, *not* the running sum of `credits_delta`.
* **Refunds are per-lot.** `HoldAllocation` records which lot each held credit came
  from, and the refund returns it as a `hold_release` lot carrying that lot's
  `expires_at`. Without it, a released subscription bundle would come back as credits
  that never expire. A portion whose lot expired while the work ran comes back already
  dead and is swept into an `EXPIRATION` row — reserved credits run out the clock, they
  are not renewed.
* **Idempotency**: `hold()` needs `idempotency_key` (unique per wallet). `capture()` /
  `release()` do not — `hold_id` already is one. A repeated capture returns the original
  charge; a repeated release is a no-op.
* **What a key's existing hold does (0.12.1).** `held` → the short-circuit returns the
  open hold, nothing new is reserved. `released` / `expired` → nothing was charged and
  nothing delivered, so the key is not spent: the same row is **re-armed** in place
  (fresh allocations out of the live lots, fresh `expires_at`, `held` again, same
  `hold_id`), so reserve → fail → release → reserve again under one key works. `captured`
  → billed and delivered: `hold()` raises `HoldKeyResolvedError` (carrying the hold and
  its status) and `billing.hold` answers `ok=False, reason="hold_already_resolved"` —
  handing back a captured hold would answer "reserved" with nothing reserved and push
  the failure to the capture. A genuine retry of a finished operation has nothing left
  to do; a NEW operation needs a new key. Every branch is decided under the wallet's row
  lock, so two re-arms racing on one released row serialise.
* `expires_at` defaults to `STAPEL_BILLING["HOLD_DEFAULT_TTL_SECONDS"]` from now, and
  `expire_holds` is the crash-safety net: a worker that dies between hold and answer
  must not lock a customer's credits forever.

## Credits that no payment provider grants (since 0.11.0)

Until 0.11.0 credits entered a wallet only through a Stripe webhook. A plan
whose bundle is not sold through Stripe — the free tier above all, but also an
invoiced enterprise agreement or a plan a host assigns from its own admin —
therefore granted **nothing at all**: its `monthly_credits_included` was a
number in a catalogue that no code path read, and those users started and
stayed at zero.

```python
from stapel_billing import services

services.grant_plan_bundle(user=user, plan_slug="free")          # current month
services.grant_plan_bundle(user=user, plan_slug="pro",
                           period_key="2026-09")                 # a named period
```

* **Idempotent per `(wallet, plan, period_key)`**, through the same unique
  `ProviderGrant` row the Stripe grants use (`provider="local"`, scope
  `plan_bundle`). Two sweeps in a month, an operator re-running the job and a
  host that also grants at signup all produce one bundle.
* **The lot expires** — default `expires_at` is the end of the `YYYY-MM` period
  the key names. A bundle that belongs to a period must die with it, or a free
  tier quietly becomes a growing balance nobody sold. A host on another cadence
  passes its own `period_key` *and* `expires_at`; an unparseable key with no
  explicit deadline is refused rather than granted forever.
* **Who is entitled is a seam**, `STAPEL_BILLING["PLAN_BUNDLE_ENTITLEMENTS"]`,
  because plan membership is host knowledge. The default reads the local
  `Subscription` row and **skips anything carrying a `stripe_subscription_id`** —
  those are granted by the provider's invoices, and granting again here would
  double them. It walks wallets, not users: a user with no wallet row has never
  touched billing, and scanning the whole user table is not a library's call.
* `tasks.grant_plan_bundles` drives it (daily in `get_billing_beat_schedule()`).
  Daily rather than monthly because the grant is idempotent per period, so the
  cost is one claim query per entitled wallet and the gain is that a wallet
  created on the 14th gets that period's bundle on the 14th.
* System check **`stapel_billing.W106`** fires when the default plan bundles
  credits and a beat-driven host has no entry for the worker.

## Partial charges and tracked debt (since 0.11.0)

`debit()` is all-or-nothing by default and stays that way. But a consumer that
has **already done the work** had only two options when the wallet came up
short: refuse a completed job, or serve it and let the shortfall vanish. Free
service that nothing records is indistinguishable from a bug.

```python
result = services.debit(user=user, credits=25, type=..., allow_partial=True)
result.debited      # 10 — what the wallet actually covered
result.shortfall    # 15 — what it did not
result.debt_id      # the CreditDebt row that remembers it
```

* Default behaviour is untouched: without `allow_partial` the call still raises
  `InsufficientCreditsError` and returns a `Transaction`. With it, the return
  value is a `DebitResult`.
* A partial debit **always writes a ledger row**, even at `credits_delta = 0`:
  the charge happened, and a debt with no transaction behind it is a number
  nobody can trace to the work that caused it.
* **A debt is not a negative balance.** The balance counts credits that exist,
  and credits already spent do not come back into existence because a charge
  failed. Driving the balance below zero would make every lot, every expiry and
  every `balance_after` in the ledger untrue; the shortfall gets its own row
  instead.
* **Collection is automatic**: every `credit()` (and therefore every grant,
  renewal, purchase and admin grant) settles the wallet's outstanding debts
  oldest-first, inside the same row lock, before the credits become spendable.
  Each collection is a real debit — it walks the lots expiring-soonest first and
  writes its own ledger row. Pass `settle_debts=False` to opt one grant out.
* The wallet endpoint publishes `debts[]` and `debt_outstanding`: an owner told
  only the balance cannot find out why their next top-up partly disappeared.

## Refund, dispute and credit-note clawback (since 0.11.0)

Three built-in webhook handlers — `charge.refunded`, `charge.dispute.created`,
`credit_note.created` — take back the credits a refunded payment bought. Before
0.11.0 nothing handled money going the other way: the card was refunded and the
credits stayed spendable.

The grant is found by the provider ids it recorded on itself (invoice, payment
intent, charge); an event naming none of them is logged and left alone rather
than guessed at. `claw_back_grant()` then splits the amount three ways:

| Bucket | Meaning |
|---|---|
| `reclaimed` | still sitting in the lots **that grant created** — taken straight back |
| `forgiven` | already expired unspent — the deployment took those credits back once already, and charging for them twice would be a second clawback of the same credits |
| `outstanding` | already spent — becomes a `CreditDebt` the next top-up collects |

Only the refunded grant's own lots are touched. Taking the shortfall out of
whatever else the wallet holds would pay a refunded subscription back with the
credits the customer bought for cash. Idempotent per **event** (scope
`clawback`) rather than per charge: a partial refund followed later by a second
partial refund of the same charge is two real clawbacks.

On provider API versions from 2025-03-31 a charge no longer names its invoice,
and a renewal grant records only the invoice. A `charge.refunded` for a renewal
charge therefore matches nothing: the credits stay with the customer and a
WARNING names the event, for a person to decide about. Package refunds still
match through the payment intent; a `credit_note.created` names its invoice and
still claws a renewal back.

## Money received and money returned, as facts (Unreleased)

A host that reports revenue needs every payment and every refund on the bus,
and needs to tell them apart.

**Every paid plan invoice announces `payment.completed`.** The fact and the
ledger row carry the provider's `billing_reason` (`subscription_create` for the
checkout that opened the plan, `subscription_cycle`, `subscription_update`,
`manual`, ...) and `attempt_count`; the fact carries `invoice_id`.

**A plan without credits still records its payment.** A paid invoice of a plan
whose `monthly_credits_included` is 0 used to write nothing and announce
nothing. It now writes a `SUBSCRIPTION_BONUS` row with `credits_delta = 0`,
`amount_cents` and no lot, and announces it with that row's `transaction_id`.
Why a row rather than a fact without one: `payment.completed.transaction_id`
promises a ledger row, the receipt subscriber is keyed on it, and a consumer that
looks it up must find it. The row keeps the wallet's invariants: no lot, so
the lots, the cached balance and `reconcile_wallet_balances` are untouched
(`balance_after` is the unchanged balance); the clawback reads only rows that
granted credits, so it never finds this one; `real_money()` counts it, because
money did arrive. The checkout that opens such a plan writes the same row; its
`subscription_create` invoice stays skipped, as for a credit plan, so the first
payment is announced once. A zero-amount invoice (trial, full discount) records
nothing.

**Refunds and lost disputes announce `payment.refunded`** in a second shape of
the fact: no `payment_id`, `refund_kind` = `refund` | `dispute`. No field means
two things: `refund_amount_minor` is THIS refund in both shapes (count returned
money with it); `amount_cents`, the payment total, exists only in the
reference-payment shape, and the schema refuses it on a credit refund, whose
payment total is `payment_amount_cents`. Optional, when resolvable:
`transaction_id` of the payment row, `package` / `plan`, `charge_id`,
`payment_intent_id`, `invoice_id`, `provider_refund_id`, `dispute_id`, `reason`,
`full`, `refunded_minor`, `payment_amount_cents`.

- Exactly once per provider refund. A charge reports refunds cumulatively and,
  on current API versions, does not list them, so each `charge.refunded`
  claims `<charge>:<amount_refunded>` (`ProviderGrant` scope `refund_fact`) and
  announces the step over the highest total already announced, under a lock on
  the wallet the payment went into. Tested against PostgreSQL with racing
  deliveries. Redelivery is silent; two partial refunds are two facts; an
  event that arrives after a later one is already inside the later fact.
  `refund_id` is a UUID derived from that key, stable across deliveries.
- Lock order: the wallet row, then the rows under it (lots, debts, ledger
  rows), then the `refund_fact` claim; the clawback beside a refund fact
  locks the same wallet. No user row is locked. The module-wide rule is in
  "Lock order" below.
- Only money this library took is announced: the payer is the wallet of a
  ledger row the refunded or disputed payment matches. A customer or
  subscription match alone is not enough: the same provider account may sell
  other things, and their refunds are not facts of this module. Anything else
  is one WARNING line and no fact.
- A row matches by the clawback's keys (`stripe_invoice_id`,
  `stripe_payment_intent`, `stripe_charge_id`) or by `paid_by`, a map of
  payment intent (or charge, for a payment without one) to amount paid,
  recorded for this purpose only. On provider API versions from 2025-03-31
  neither an invoice's events nor a charge or a dispute say which payment
  paid which invoice; the `invoice_payment.paid` event does, and its payment
  is added to `paid_by` on every row of that invoice (a renewal, or the
  checkout that opened the plan), so each partial payment of an invoice is
  attributable. An `invoice_payment.paid` that arrives before its invoice's
  row is picked up from the stored event when the row is written, and read
  again once that row commits, which covers one handled while the row was
  still uncommitted. A refund names both the charge and its payment intent,
  so the charge id is added to `paid_by` beside the intent; a later dispute
  that names only the charge is then found by it. A plan
  checkout also records the session's `payment_intent` there when it has one
  (the provider sets it only in `payment` mode; a subscription checkout's
  first payment is tied through its invoice). A package checkout's row
  already records its payment intent.
- **Hosts must subscribe their webhook endpoint to `invoice_payment.paid`.**
  Without it renewals are still announced, through the fallback below, at
  the cost of one provider call per refund or dispute.
- Fallback: a refund or lost dispute whose payment matches no row by any key
  (a row written before this version, a missed `invoice_payment.paid`) asks
  the provider once for the invoice payments of its payment intent
  (`PaymentProvider.fetch_invoice_payments`; Stripe `GET /v1/invoice_payments`)
  and records the answer in `paid_by` before the handler runs. The call is
  made outside the handler's transaction, through the handler's `prepare`
  step, which `apply_stored_event` runs first; a host that overrides
  `charge.refunded` or `charge.dispute.closed` keeps it by setting `prepare` on
  its handler. `StripeWebhookView` opts out of `ATOMIC_REQUESTS` on every
  database alias (it manages its own transactions). The lookup is still
  skipped, with one WARNING, when the ledger's database connection is in a
  transaction anyway (an atomic block, or autocommit switched off): the
  provider is never called from one, and attribution then relies on the
  recorded keys only.
  Outcomes:
  - connection error, timeout, 3xx, 401, 409, 429, 5xx, an answer that is
    not a JSON object, or the deadline spent (`ProviderUnavailable`): the
    delivery fails with HTTP 500 and the provider redelivers it; a broken or
    rotating key is retried this way, never silently left without a fact;
  - any other 4xx (`ProviderRejected`, e.g. a restricted key without access
    to invoice payments): one WARNING naming the HTTP status, and the event
    goes on unattributed, so it is not redelivered for days;
  - an answer naming no invoice of ours: one WARNING, no fact;
  - a provider that cannot list invoice payments (`NotImplementedError`; the
    mock provider answers with none): logged, the event goes on.
- The Stripe lookup uses its own `requests` session, not the SDK's client
  (the SDK fills `stripe.default_http_client` on its first call, with an
  80-second timeout, retries and `Retry-After` sleeps), so it works on every
  allowed SDK (stripe `>=8,<12`; `StripeClient.raw_request` exists only from
  11.0.0). It goes to `stripe.api_base` through `stripe.proxy` and the SDK's
  CA bundle, follows no redirects, retries nothing, never sleeps and keeps
  no cookies (a reject-all policy, cleared after every request). Bounded:
  one deadline of 8 seconds for all pages (at most 5; none starts with
  less than 0.5 s left; each answer streamed and capped at 1 MiB). A socket
  timeout alone bounds one wait, not a read a server feeds a byte at a
  time, so once a connection is up a watchdog thread shuts its socket at
  the deadline: sending the request and reading its headers and body end
  then, within ~0.1 s. Opening a connection (TCP connect, proxy tunnel,
  TLS handshake) is bounded per socket wait only, each at most 2 s. Not
  bounded: name resolution (DNS), which the system resolver does without
  a timeout.
  The deadline exists because a webhook delivery is waiting and the
  provider asks for a quick answer without publishing a number.
  `STRIPE_LOOKUP_USES_SDK_HTTP_CLIENT = True` sends it through
  `stripe.default_http_client` instead: that client follows redirects and
  its own timeout and retries apply, not the deadline; while that client
  is still `None` (before the SDK's first call) the lookup's own session is
  used. It
  sends `Stripe-Version: 2025-03-31.basil`, the first version with that
  endpoint. The key is placed in the request inline; still keep
  `Authorization` on the error tracker's denylist, as for any provider call.
- A stamp that fails after the invoice's row committed is logged once and
  not retried; the fallback lookup heals that row when its refund or
  dispute arrives.
- Known limits: Connect is not supported (no `Stripe-Account` header; this
  module makes no call on behalf of a connected account); the lookup
  filters by payment intent only, because the
  provider's list filter accepts `payment[type]` = `payment_intent` or
  `payment_record` and has no charge filter, so a dispute naming no payment
  intent, on a payment never refunded and never looked up, stays
  unattributed; it reads at most 5 pages of 100 within its deadline; the stored-events read
  (`invoice_payment.paid` events whose payload names the invoice) filters a
  JSON path with no index of its own beyond `(event_type, received_at)`, so
  its cost grows with the events kept.
- The clawback does not read `paid_by`: a refunded renewal still keeps its
  credits (an owner decision).
- A dispute is announced when it closes **lost**: only then is the money gone,
  and a won one returned nothing, so no fact has to be taken back. The credits
  are still clawed back when it opens. `credit_note.created` is not announced:
  a credit note that returns money does so through a refund of the charge,
  which is announced.

**Not handled.** A refund that later fails at the provider stays announced:
the claim is the charge's cumulative `amount_refunded`, refund status is not
checked, and there is no `charge.refund.updated` / `refund.*` handler. `full` on
a dispute compares the disputed amount with the recorded payment, so a dispute
after a partial refund reads `false`.

**Known defect, not changed here: a mid-period plan change invoice.** An invoice
with `billing_reason = subscription_update` grants the plan's whole monthly
bundle again, on top of the bundle the period already received
(`tests/test_proration_invoice.py` pins it). The fix is an owner decision.

## Declined payments (since 0.14.0; final attempt since 0.24.1)

`invoice.payment_failed` emits `payment.failed`; the bundled subscriber sends
`billing.payment_failed` once per invoice however often the provider retries,
and once more (`final_attempt: true`, copy that does not promise another try)
when the invoice says `next_payment_attempt: null` on automatic collection.
`charge.failed` is for one-off purchases only: a charge that names an invoice
is skipped, and because current API versions no longer put the invoice on a
charge, a host that sells subscriptions should not subscribe its endpoint to
`charge.failed` at all — the same declined renewal would be told twice.

## Read-only affordability (since 0.11.0)

`services.can_afford(user=..., credits=N)` / `billing.can_afford` answers "would
this charge go through" **without** taking a lock, creating a hold, a lot or an
allocation. It exists because consumers were pre-flighting with a real `hold()`
they immediately released — and every such probe returned the credits as a
*new* `hold_release` lot, so an affordability check per request grew the
customer's lot table without bound and slowed every later spend.

It answers from the lots, not from `Wallet.balance`: lots past their deadline
that the sweep has not reached yet still count in the cache, and a debit would
refuse them. Nothing is locked, so two callers can both be told yes — the
caller that needs the answer to *stay* true takes a hold.

## Reference payments (since 0.26.0)

Pay for **N host-owned references in one payment** (an "all of these" button).
Billing never learns what a reference is: it knows `(reference_type,
reference_key)`, asks the host to quote it, keeps what it was told, measures
the provider, and announces the result. The reference owner settles.

```
POST payments {items, method, idempotency_key, return_url?, expected_amount_minor?, confirmation?}
  → quote every item (REFERENCE_TYPES[type].quote_function | quote_callable)
  → one scope, one currency, merchant = MERCHANT_RESOLVER(scope_key)
  → phase 1: Payment(created, no provider_ref) + items, COMMIT   ← the intent
  → phase 2: provider.create_payment(Idempotence-Key = payment id), no transaction
  → phase 3: apply_snapshot under the payment's row lock → pending + confirmation
callback  → provider.verify_callback (transport) → fetch_payment → apply_snapshot
poll job  → fetch_payment (or resume the create) → apply_snapshot
```

### Creation: no lock while the provider answers (Unreleased)

- **Intent** = `status == "created"` and `provider_ref == ""`: written and
  committed before the provider is asked, so a callback that overtakes the
  create's answer finds it (by the payment id in the provider object's
  metadata) and a crash leaves a row the poll can heal.
- **One submitter at a time.** `next_check_at` is the lease: the creating
  call holds it from its INSERT (`PAYMENT_POLL_FIRST_SECONDS`); a replay with
  the same key, `?refresh=true` and the poll take it with one conditional
  UPDATE, and give it back when the provider did not answer. Concurrent
  creates with one key make one provider call: the INSERT's unique
  `(payer_id, idempotency_key)` picks the winner, every other caller gets
  `200` with the intent as it stands (`status: created`, `confirmation:
  null`) and reads `GET payments/{id}` again. Keep
  `PAYMENT_POLL_FIRST_SECONDS` above the adapter's HTTP timeout; past it a
  second submit may start, and the provider idempotence key is what keeps it
  to one provider payment.
- **Healing.** The poll re-submits an intent with its key (the provider
  answers with the object it already holds, or creates it). Past the bound
  (`RESUBMIT_WINDOW`, 23 h, or `PAYMENT_POLL_GIVE_UP_SECONDS` if shorter)
  nothing is re-sent: the intent becomes `expired` with reason
  `provider_unconfirmed` and `payment.failed` is emitted. The expiry is an
  intent's one end: every path that meets an intent past the bound (poll,
  callback, replay, refresh; desk matching or not) expires it, the give-up
  horizon never stops an intent's polling, and the poll finds it by state
  and bound whatever its schedule or review flag — except an intent whose
  re-submit the provider rejected (`resubmit_rejected`, "Polling never
  stops silently" below), which is not expired. A payer's replay past the
  bound answers with the intent as it then stands: `expired`, or still
  `created` while a submit's lease may run (the next poll expires it). The
  expiry takes the lease in the same conditional UPDATE, and no submit is
  claimed past the bound (the claim fails and the caller treats the intent
  as past it), so every lease ends by the bound plus one lease and an
  intent whose submit is in flight is not expired while the provider
  answers within one lease (`PAYMENT_POLL_FIRST_SECONDS`, 60 s by
  default); beyond that the outcome is as in the late-object rules below
  (`late_submit` / `late_success` review). A provider object that turns up later still matches
  by the payment id and goes to `needs_review`: `late_success` when paid,
  otherwise `late_submit` — the row stays `expired` and in the polling set
  until that object is final (a later success then moves it to
  `late_success` with a second `payment.needs_review`), or until
  `PAYMENT_POLL_GIVE_UP_SECONDS` after the object turned up (a failing fetch
  included): then it goes on in the polling tail, and without a final
  answer by its end it stays in review with `poll_gave_up` as well.
- **Phase 3 is the state machine.** A callback that settled the payment
  first wins; the create's older answer is recorded as `stale`.
- **No caller transaction.** Every public entry point that reaches the
  provider — `create_payment`, `refund_payment`, `refresh_payment`,
  `refresh_refund`, `handle_callback`, `poll_payments` (once, before any
  row) and `apply_snapshot` when the snapshot leads to a capture — raises
  `payments.ProviderCallInTransaction` inside an open `transaction.atomic()`
  or with autocommit off (rows would stay invisible and locked for the whole
  provider call). Every payment view that reaches the provider opts out of
  `ATOMIC_REQUESTS` (`payment_views.ProviderCallViewMixin`); a host view
  uses the mixin or `transaction.non_atomic_requests`, and code in a
  transaction calls them from `transaction.on_commit`. The wrapping blocks
  of Django's `TestCase` and pytest-django's `db` fixture do not count.

### One payment per reference: the claim (Unreleased)

- **Claim.** For every item whose type does not allow repeat payments
  (`allow_repeat_payments` false, the default), phase 1 also inserts a
  `PaymentReferenceClaim(reference_type, reference_key, payment)` row,
  unique per reference, in the transaction that inserts the payment, in
  sorted reference order. A type with `allow_repeat_payments: true` is never
  claimed.
- **Refusal.** A second payment for a claimed reference — another payer, or
  the same payer with a new idempotency key — is refused with `409
  reference_not_payable`, `params` `{reason, reference_type,
  reference_key}`: `reason` is `payment_in_progress` while the holder is
  `created` / `pending`, `paid` while it is `succeeded` and not refunded in
  full. Nothing is written and the provider is not asked. A replay with the
  same `(payer, idempotency_key)` still answers with the same payment. The
  same `409` with `params.items` (and no `reason`) is the host's quote
  refusing an item: a client tells the two shapes apart.
- **Paid, claim or not.** "Refunded in full" means the sum the provider
  took (`provider_amount_minor` when it measured one, else `amount_minor`):
  an overpayment keeps the reference until it is back too. A reference
  with any `succeeded` payment not refunded in full is refused as `paid`
  before a claim is even tried, and also when an ended payment holds a
  stale claim: a payment paid before the upgrade has no claim.
- **Late success.** A payment that ended unpaid and then turned out paid
  (`late_success`) takes its claim back under its row lock, each INSERT in
  a savepoint; it collects a claim whose holder ended, and leaves one a
  live or paid payment took meanwhile (that payment is flagged
  `repeat_reference_payment` when it succeeds). It holds the row locks of
  every payment on its references, so a create that claimed one of them
  (uncommitted) and now waits for one of those rows would close a cycle:
  each INSERT waits at most `PAYMENT_CLAIM_LOCK_TIMEOUT_MS` (Postgres
  `lock_timeout` for that savepoint), then leaves the reference to the
  create, logs an error, and the payment is still booked `succeeded`.
- **Lost lock waits.** A deadlock victim or a lock timeout (SQLSTATE
  `40P01` / `55P03`) rolls its transaction back whole; billing runs it once
  more, and a second loss is `PaymentBusy` (nothing written). Callbacks and
  the prototype mock routes (`payments/{id}/mock` answers `outcome: "busy"`)
  answer it 503, the poll counts it `unavailable` and reschedules, a create
  refuses the claim step that lost twice as `payment_in_progress`, an
  unapplied create answer leaves the intent for the next resume, an
  unapplied refund answer leaves the refund pending. The operator calls
  raise `PaymentBusy`: call again.
- **Backfill.** `manage.py billing_backfill_reference_claims [--dry-run]`,
  run after deploying the release that adds the claim (and once more when
  the last 0.28.x pod is gone), claims the references of open payments
  written before it, oldest first, under each payment's row lock. A
  reference another payment claims is reported as `contested` and left;
  the contested lines are kept nowhere else, so save the output. A payment
  whose claim waits past the lock timeout is reported `busy` and left (run
  again). Paid and ended payments are not claimed. A rerun changes nothing.
- **Decision.** The INSERT runs in a savepoint; on a conflict the holder's
  row is locked (`select_for_update`) and read in the same transaction.
  A holder that ended unpaid or was refunded in full loses its claim right
  there and the INSERT is tried exactly once more; a second conflict refuses
  (`payment_in_progress`). Two payers racing for one reference: one payment,
  one provider call, one `409`.
- **Release.** The claim is deleted when its payment moves to `failed`,
  `cancelled` or `expired` (any path: provider answer, first submit
  refused, intent past its bound, `close_stuck_payment`) and when a refund
  brings `refunded_minor` to the sum taken (`provider_amount_minor`, else
  `amount_minor`). A partial refund keeps it. A
  release deletes only the payment's own claim and is idempotent.
- **Older pods.** Migration 0016 only creates the table. A 0.28.x pod
  writes payments without claims and never releases one; a claim it leaves
  behind on a payment it ended is collected by the next payment that needs
  the reference. `repeat_reference_payment` review stays the backstop for
  two payments that succeed for one reference anyway (one written without a
  claim, or a late success).

### Seams

| Key | Default | Contract |
|---|---|---|
| `REFERENCE_TYPES` | `{}` | MERGE `{type: {"quote_function": "<comm fn>" \| "quote_callable": "<dotted>", "allow_repeat_payments": bool, "single_item_only": bool}}`. `allow_repeat_payments` (default false): false means one open or paid payment per reference (the claim above); true turns the claim and the `repeat_reference_payment` review off for the type. `single_item_only` (since 0.26.1, default false): the type's consumers read only the single-reference fact shape, so the type is refused in a multi-item payment (400 `payment_items_single_only`, `data.reference_types`) instead of being paid and never settled. The quote receives `{reference_type, reference_key, payer_id}` and answers `{payable, amount_minor:int, currency, scope_key, description, facets:{k:v}, reason}`. Access is the host's: a reference the payer may not pay answers `payable: false, reason: "forbidden"`. A payable answer without an integer amount, a currency or a scope is "unmeasured" → 503, nothing created. |
| `MERCHANT_RESOLVER` | `stapel_billing.merchants.settings_merchant_resolver` | `callable(scope_key) -> Merchant \| mapping \| None` (no_env). `Merchant(provider, account_id, secret, methods, enabled, test, recipient_name, currency, reason, options, desk_ref)`; `secret` is `repr=False`, never persisted, never logged. `desk_ref` (Unreleased): the host's opaque id of the cash desk, a string of at most 64 characters; it may not equal the secret, and neither may contain the other once the contained one is at least `SECRET_OVERLAP_MIN_LENGTH` (8) characters long (`merchants.InvalidMerchant`, a `ValueError`; `E109` for a `MERCHANTS` entry). A resolver answer that breaks these rules is treated as no merchant on every path, logged with the scope and the rule but not the value. `None` / disabled = payments unavailable (409 `payments_unavailable` with `reason`; a callback answers 503). For an existing payment that recorded its `desk_ref`, `None` is the desk condition instead (below): a payer's replay answers 200 with the intent as it stands (no provider call), `refund_payment` answers 409 `payments_unavailable` with `reason: desk_changed`. A resolver that raises is a transient error in the poll (it goes on) and in callbacks (503); on a caller's path (create, replay, refresh, refund, `refresh_refund`) the exception propagates to the caller. |
| `MERCHANTS` | `{}` | For the default resolver: `{scope_key \| "*": {provider, account_id, secret_env, methods, enabled, test, recipient_name, currency, options, desk_ref}}`; `secret_env` names an env var read per call. |
| `REFERENCE_PROVIDERS` | `{}` | MERGE `{name: dotted PaymentProvider}` over the registered adapters and the built-ins (`providers/registry.py`). |
| `PAYMENT_SCOPE_PROVIDER` | `stapel_billing.payments.StaffPaymentScopeProvider` | `has_capability(request, scope_key, capability) -> bool` (no_env). Default: staff only (fail-closed). A host answers from its membership/roles. |
| `PAYMENTS_VIEW_CAPABILITY` / `PAYMENTS_REFUND_CAPABILITY` | `billing.payments.view` / `billing.payments.refund` | Asked of the scope provider for `payments/scope`, other people's `payments/{id}`, and refunds. |
| `PAYMENT_RETURN_URL`, `PAYMENT_RETURN_URL_PREFIXES` | `""`, `[]` | Fallback return URL; exact prefixes (app deep links) accepted besides the redirect origin allowlist. |
| `PAYMENT_POLL_*`, `PAYMENT_REFRESH_MIN_SECONDS` | 60 s first, ×2 up to 1800 s, give up after 3 days; 100 per run / 50 s; 10 s | Polling backoff and bounds; how often a payer's `?refresh=true` may ask the provider. |
| `HELD_PAYMENT_POLICY` | `"capture"` | A payment the provider holds for capture (`ProviderPayment.awaiting_capture`) although it was created to be taken at once: `capture` takes it (the payer already paid; amount must match, else `held_amount_mismatch`), `wait` leaves it to the provider's deadline. |

`merchant.options` is provider-specific and read by the adapter (see its
MODULE.md). For the mock: `checkout_base_url` (prefix of the tester page URL) and
`refund_status` (`succeeded` default, or `pending`: finish it with
`payments.drive_mock_refund(refund, "succeeded" | "canceled" | "pending",
deliver=True)`; `deliver=False` leaves it to the polling job).

Services (`payments.py`): `create_payment(...) -> (Payment, created)`,
`quote_items(items, payer_id) -> QuoteSet`, `apply_snapshot(payment_id,
ProviderPayment, source=)`, `refresh_payment(payment)`,
`handle_callback(provider, body=, headers=, source_ip=) -> (http_status,
outcome)`, `poll_payments()`, `refund_payment(payment_id, idempotency_key=,
amount_minor=)`, `refresh_refund(refund)`, `record_settlement(payment_id, status, reason)`,
`filter_payments(qs, ...)`, `drive_mock(payment, outcome)`.

### Recipient snapshot (Unreleased)

`Payment.recipient_name` and `Payment.desk_ref` are copied from the resolved
merchant in the transaction that writes the intent, and never change: a
replay with the same key after a configuration change returns the original
payment with its original snapshot (`desk_ref` is server-resolved and NOT
part of `request_fingerprint`). Facts and `GET payments/{id}` read the row;
`payments/options` and `payments/quote` show the LIVE `recipient_name` —
who the payer would pay now. Blank = not recorded (rows written before the
columns existed; no backfill). The admin shows both read-only.

Enforced in the model: `Payment.save()` refuses a change of either column
on an existing row (`models.FrozenFieldError`), and
`Payment.objects....update()` / `bulk_update()` / `bulk_create(update_conflicts=True,
update_fields=[...])` refuse to write them. Not protected: raw SQL,
`Payment._base_manager` or a host's own queryset class, migrations'
historical models, and `save(force_update=True)` on an instance built by
hand with an existing pk (it has no loaded snapshot to compare with, and
the guard does not spend a query per save to fetch one).

The columns carry a database default `''` as well, so the previous release
can still insert during a rolling deploy.

**The live desk is checked before every provider call** on an existing
payment, and a mismatch is a condition re-checked on every attempt, not a
state. A payment that recorded a `desk_ref` differs from a live merchant
that names another desk, names none, or is missing; a payment that recorded
none (written before the host supplied desks) is not compared on the desk,
so it is not stranded. An intent is also compared on `provider`,
`merchant_account_id` and `test`, which decide where a re-submit lands.
The one exception is the mock driver (`drive_mock`, `drive_mock_refund`,
prototype posture only), which asks the `mock` provider without a desk
check: it holds no real credentials. While they differ:

- No provider call is made with the other credentials: no re-submit
  (replay, poll, `?refresh=true`), no re-fetch, no capture (including one
  reached through a host's `apply_snapshot` call without a merchant), no
  refund call.
- A payment billing still measures (open, or a late row) keeps its normal
  backoff and its normal horizons (`PAYMENT_POLL_GIVE_UP_SECONDS`, the
  intent's bound), with the evidence in `Payment.desk_changed_at` (below)
  and the informational marker `last_error = "desk_changed"`; `refresh_payment` answers
  `desk_changed`, the poll report counts `desk_changed`. A check asks no
  provider (a handful of queries on the row). Each poll run logs one
  WARNING line with how many polled payments and pending refunds are
  waiting. On an intent the mismatch is recorded only when it holds back a
  due re-submit (or meets a callback); a flap while no re-submit was due
  leaves no trace.
- A payment in a final state (succeeded, failed, cancelled, expired without
  a late object) is not touched by a refresh (`desk_changed`, nothing
  written). A provider callback for it is journaled and answered `503`, and
  schedules one re-measurement (`next_check_at` from the first interval,
  `last_error = "desk_changed"`, `desk_changed_at` = that moment; no flag,
  no fact): once the desk matches, one fetch through it applies whatever
  the provider says (a reversal after success is `status_after_success`; a
  duplicate ends untouched) and the row leaves the poll set. Not measured
  `PAYMENT_POLL_GIVE_UP_SECONDS` after that callback, it is
  `desk_unreachable` and goes on in the polling tail. A callback that names an expired
  intent (no `provider_ref`, so nothing to fetch later) is
  `desk_unreachable` at once.
- A callback for an open payment or a pending refund is journaled and
  answered `503`; one for a finished refund is answered `200 duplicate`
  (a finished refund takes no new answer: a fetch would change nothing).
- `refund_payment` is refused with 409 `payments_unavailable`,
  `reason: desk_changed`, and records nothing on the payment; a pending
  refund (polled, re-fetched after its callback, or replayed) records its
  evidence in `PaymentRefund.desk_changed_at` and keeps
  `last_error = "desk_changed"`, its normal backoff and horizon.
- A mismatch episode of an open or late row older than
  `PAYMENT_DESK_CHANGE_GRACE_SECONDS` (default 3600) also sets
  `needs_review` / `desk_changed` (one `PaymentStatusChange` per episode)
  and emits `payment.needs_review`; at most one such fact per payment per
  24 h (`payments.DESK_NOTIFY_INTERVAL`). An episode inside those 24 h is
  flagged but never notified (the limit suppresses, it does not defer).
  This flag is information: it does not stop polling and clears itself on
  a match. An episode begins when a mismatch is met while the marker is
  absent; `desk_changed_at` then moves to that moment (the marker times
  only this flag, never a money decision).

**Desk evidence is one field per object.** `Payment.desk_changed_at` and
`PaymentRefund.desk_changed_at` mean "a mismatch was seen and this object
has not been measured through its desk since". Set when a due check, a
callback, a replay or a refresh meets the mismatch (no usable merchant for
a payment that recorded its desk included). Cleared only by a measurement:
`apply_snapshot` applying a provider answer for the payment, `_apply_refund`
receiving a provider answer for that refund, and for an intent with no
provider object, taking the lease to send a re-submit through the matching
desk. A match alone, a transient error, a rejected object or a stopped poll
do not clear it.

**The poll is fair in both directions.** Every run handles two
populations independently. First, rows waiting for their desk, oldest
`next_check_at` first, up to `DESK_SCAN_FACTOR` (10) times
`PAYMENT_POLL_BATCH`: compared again, no provider call, not counted in the
batch; a row whose desk matches is released into the due set. Then up to
`PAYMENT_POLL_BATCH` rows that ask the provider, released rows last (asked
in this run when the batch has room, otherwise in the next). Waiting rows
cannot starve other payments, and a stream of other payments cannot keep
waiting rows from their horizon. Worst case at the defaults (batch 100,
`PAYMENT_POLL_MAX_INTERVAL_SECONDS` 1800): 1000 waiting rows are compared
per run, so N waiting rows are each compared at least every
max(1800 s, ⌈N / 1000⌉ poll runs) — 10 000 rows with a 60 s beat: every
10 minutes, well under the ceiling. A row reaches `desk_unreachable` at
its first comparison past the horizon.

**An object whose polling stops while it carries desk evidence ends in
`desk_unreachable`** — the provider may hold money for this payment; check
it in the provider's cabinet for the desk named in `desk_ref`:

- an open payment (it has a `provider_ref`) or a late row at its give-up
  horizon (`PAYMENT_POLL_GIVE_UP_SECONDS`), whether the desk still differs
  or came back without a fetch through it answering before the horizon —
  the row then goes on in the polling tail (below), where a measurement
  through the restored desk clears the flag and applies its result;
- an intent that expires (`provider_unconfirmed`) after a mismatch held
  back a due re-submit and no re-submit was sent through the matching desk
  since — whatever the grace setting (a re-submit sent and left unanswered
  is the ordinary `provider_unconfirmed` uncertainty, not the desk's);
- a final row's re-measurement (above) not measured by its horizon, or a
  callback naming an expired intent during a mismatch (only the callback
  path takes a mismatch met at or after the intent's bound as evidence: a
  poll or a refresh checks the bound before the desk, and the intent
  expires unflagged unless it already carries evidence);
- a pending refund entering its tail at the horizon, or given up
  (`PaymentRefund.poll_gave_up_at`: the end of its tail, its create
  unanswered past the provider's idempotence window — `refresh_refund`
  answering `unsubmitted` — or a rejected re-send) — flagged on the payment.

Without evidence no desk flag is raised: an open payment whose object is
`rejected` or whose fetch keeps failing while its desk always matched
enters the tail at its horizon with the error log, and ends in
`poll_gave_up`, not `desk_unreachable`.

One `payment.needs_review` (`review_reason: desk_unreachable`) per
episode: a raise is new when no `desk_unreachable` history row follows the
last `desk_measured`. **The flag is owed by every object carrying
evidence**: the payment itself, and each of its pending refunds. Time,
configuration and a desk match do not clear it. It is evaluated after a
successful payment measurement (`apply_snapshot`) and after a successful
refund measurement (a provider answer for a pending refund); when no owner
remains it clears (history `desk_measured`), the slot falls back to a
`late_success` / `late_submit` the row recorded before (or the review
ends), and the measured result then applies by the usual rules — a clean
success emits a plain `payment.completed`, a contradiction or a late
success raises its own reason. No decision about the flag reads
`last_error`.

When the live merchant matches the payment again inside its horizon,
processing resumes by itself: at once for a payer's replay or
`?refresh=true` (the mismatch's schedule is not a lease); a released row
otherwise resumes at its next desk comparison, up to
`PAYMENT_POLL_MAX_INTERVAL_SECONDS` later. A `desk_changed` flag that no
higher reason replaced is cleared (`needs_review = false`, history row
`desk_matched`); the evidence stays until the first measurement, and a
success then emits a plain `payment.completed`. A replay of a payment the
provider answered returns it as before, whatever the live desk.

After `desk_unreachable`, the human path: restore the desk (or a resolver
answer with its credentials), then an operator calls
`payments.refresh_payment(payment)`: it measures any payment that has a
`provider_ref`, past its horizon and in a final state too, and the result
applies as above. (`GET payments/{id}?refresh=true` measures only
`created` / `pending` rows; it is the payer's path, not the operator's.)
An expired intent has no `provider_ref`: nothing billing holds names the
provider object, and a refresh answers `duplicate`. Only the provider's
own record identifies it — by our payment id, which was its idempotence
key and is in its metadata; a provider callback that names that id still
records it (`late_success`).

A pending refund with evidence keeps the flag through any measurement of
the payment, and through its own transient failures. The operator calls
`payments.refresh_refund(refund)` for each such refund after restoring the
desk; when the last owner is measured through the desk, the flag clears
(`desk_measured`) and the refund's result applies (`payment.refunded` /
`payment.refund_failed`). A refund whose create answer was lost and whose
idempotence window passed has no provider id: `refresh_refund` answers
`unsubmitted`, nothing billing holds can find it, and the payment stays
flagged until a person checks the provider (the provider's refund carries
our refund id as its idempotence key) and calls `payments.resolve_review`.

No usable merchant (the resolver answers `None`, or a merchant that
breaks a rule) is the same condition as another desk for a payment that
recorded its `desk_ref`: evidence, marker, grace flag, horizons,
`desk_unreachable`, the grace flag clearing when a usable merchant for the
desk returns. A resolver that raises is a transient error in the poll and
in callbacks: a poll run logs it, reschedules the row (no stamp) and goes
on with the rest of the
batch; a callback is answered 503. Nothing is stamped from a raise. On a
caller's path it is the documented "unavailable", never an unhandled
error, nothing changes and one ERROR line names the scope:
`quote_items` / `create_payment` answer 503 `quote_unavailable` (nothing
written), a payer's replay of an intent and `refund_payment` (either
check; no refund row is written by the first) answer 502
`payment_provider_unavailable` (retry with the same key),
`refresh_payment` / `refresh_refund` raise
`payments.MerchantResolverFailed` (a `ProviderUnavailable`; the detail
view's `?refresh=true` returns the stored answer), and `payments/options`
answers `available: false`, `reason: "resolver_unavailable"`. A resolver that raises at every poll through
a row's horizon moves it into the tail, and through the tail's end into
`poll_gave_up` (no desk flag: nothing was stamped).

A measurement through the desk also clears a `desk_changed` flag raised
meanwhile (for example by a mismatch seen while the fetch ran) before its
result applies: `payment.completed` never carries a desk reason.

A settled row's re-measurement is scheduled by a callback when it has no
schedule (`next_check_at` empty), whatever stamp an older worker left.
Its horizon applies to every outcome: a fetch that keeps failing, or an
object that is not this payment's (`rejected`), is `desk_unreachable` at
the horizon with one fact and goes on in the tail.

Known limits:

- The resolver receives only `scope_key`; with several desks per scope,
  choosing one is the host's business (its resolver returns the chosen
  desk's merchant).
- Without a `desk_ref` on the payment, desks cannot be compared: a host that
  swaps credentials under the same account id cannot be told apart, the
  re-fetch uses the new credentials and only the measured account is
  compared (`recipient_mismatch`; for an intent, the account itself).
- Credentials for a past desk have no seam: a retired desk's open payments
  end in `desk_unreachable` at their horizon and are settled by a person at
  the provider.
- During a rolling deploy, workers still on 0.27.1 do not check the desk:
  they may call the provider with the scope's current credentials.
- A re-submit sent through the matching desk whose answer is lost, followed
  by another desk change until the bound, expires unflagged (the payer
  never got a confirmation URL; the ordinary `provider_unconfirmed` case).
- A callback redelivered after a settled row's horizon re-arms one more
  re-measurement cycle.
- Released rows are not prioritised: after the run that released them
  they queue first-in-first-out (by `next_check_at`) with live rows for
  the provider-asking batch, so under a sustained backlog a released row
  waits its turn like any due row.
- A `payment.refunded` for a later refund carries the payment's current
  review reason (`desk_unreachable` included) like every other reason.
- A missing merchant that flaps slower than the grace costs one
  `desk_changed` and one `desk_matched` history row per episode (the fact
  stays limited to one per 24 h).
### Polling never stops silently (Unreleased)

A payment or refund billing stops measuring closes only on a final measured
"not paid"; without one it keeps its state and goes to review — nothing
unmeasured counts against the customer.

- **The tail.** At its give-up horizon a payment with a provider object
  (open, a late row, a final row's callback-scheduled re-measurement)
  enters the tail (`Payment.poll_tail_at`): asked every
  `PAYMENT_POLL_TAIL_INTERVAL_SECONDS` (21600) for
  `PAYMENT_POLL_TAIL_SECONDS` (2592000) after it entered. A pending refund
  past the horizon counted from its creation does the same. Every poll run
  asks tail rows last — after the desk comparisons, the live payments and
  the live refunds — at most `PAYMENT_POLL_TAIL_BATCH` (20) of them,
  payments first, so a tail backlog never delays a live row and live rows
  never take the tail's slots. An open payment with a provider object that
  an older release stopped polling (no schedule, no stop evidence) is taken
  into the tail, whether or not it had entered one: one whose tail has
  already ended is given up at once if the answer is still not final
  (`poll_gave_up`). A payment whose `poll_gave_up` a person resolved stays
  out of the poll.
- **Inside the tail** the usual rules apply to every answer: a final unpaid
  answer fails the payment (`payment.failed`) or the refund
  (`payment.refund_failed`); a success completes it (`payment.completed`,
  `payment.refunded`; `late_success` on a late row); a desk mismatch or a
  transient error reschedules it at the tail interval. `desk_unreachable`
  is raised at the horizon as before and cleared by a measurement through
  the restored desk in the tail.
- **The end of the tail** without a final answer (the provider kept
  answering non-final, or nobody could ask it): the row keeps its state,
  leaves the poll set and records `poll_gave_up_at` (payment or refund);
  the payment is flagged `poll_gave_up` (`resolution: manual`, one fact per
  episode). The flag is owed by every object carrying that evidence: the
  payment, and each pending refund stopped after the payment's review was
  last resolved. It clears (history `poll_measured`,
  `payment.review_cleared` with `cleared_by: measurement`) when a
  measurement finds the object final — an operator's `refresh_payment` /
  `refresh_refund`, a provider callback — and no owner remains; a non-final
  answer leaves it. `resolve_review` ends it; a refund it ended stays out of
  the poll.
- **A rejected re-submit.** Billing re-submits a create whose answer was
  lost with the same key. When the provider rejects that re-submit
  (`ProviderRejected` from `create_payment` on an intent with an earlier
  unanswered submit — a journaled create `error` or a rescheduled check —
  or from `refund_payment` on a pending refund re-sent by the polling job or
  a payer's replay), the rejection says nothing about the object the first
  submit may have made, and the provider interface has no fetch by key. The
  row stays open (an intent stays `created` and is neither re-sent nor
  expired; a refund stays `pending` and is not re-sent), records
  `poll_gave_up_at` and the payment is flagged `resubmit_rejected`
  (`resolution: manual`). A payment's clears when its provider object turns
  up (a callback naming the payment id ties it, cleared by `measurement`;
  or a person attaches it with `attach_provider_object`, below, cleared by
  `operator`), or when a person who found none at the provider records the
  intent unpaid with `record_payment_outcome` (below), which also releases
  its reference claim; a refund's when a person checked the provider (the
  provider's refund carries our refund id as its idempotence key) and
  recorded it failed with `record_refund_outcome` (below), which also frees
  its amount; `resolve_review` ends the review only. The
  first submit's rejection still fails the row. A refund records its first
  send (`PaymentRefund.submitted`: `False` when written, `True` from just
  before the first provider call; NULL on a row an older release wrote,
  taken as sent): a row written and never sent — `refund_payment` wrote it
  and could not ask the provider, for example its merchant resolver raised
  on the second desk check — fails on the rejection of its first send,
  whoever sends it (a replay, the polling job), and is sent past the
  idempotence window too.
- **Durable evidence, never `last_error`.** `last_error = "poll_stopped"`
  is no longer written. A pending refund that carries it from an older
  release is not polled again: the poll records its stop
  (`PaymentRefund.poll_gave_up_at`) and flags its payment `poll_gave_up`,
  and the database check `W111` counts such refunds until they are final;
  its hint names the call for each: `close_stuck_refund` measures and
  closes one with a provider object, `record_refund_outcome(outcome="failed")`
  records one without that paid nothing out.

Known limits: during a rolling deploy a 0.28.0 worker stops a row at its
horizon, also one already in the tail (an open one is taken back into the
tail by the next 0.29 run, or given up there when its tail has ended; a
late row or re-measurement it stopped stays stopped), stops a pending
refund as `poll_stopped` (the next 0.29 run flags its payment), does not
record a refund's first send, and expires an intent whose re-submit was
rejected (`resubmit_rejected`) at its bound although its provider object
may exist — such a payment ends `expired` (`provider_unconfirmed`), and an
object that turns up later raises `late_submit` / `late_success`. A payment
intent with no provider answer still ends by expiry at its bound
(`provider_unconfirmed`): it has no provider object to measure.

### Provider interface additions (`providers/base.py`)

Non-abstract on `PaymentProvider` (Stripe keeps working; calling them on a
provider without them raises `ReferencePaymentsUnsupported`). Every call gets
the scope's `Merchant` — credentials travel per call, so one provider instance
serves many merchants.

| Method | Contract |
|---|---|
| `create_payment(*, merchant, request: ProviderPaymentRequest) -> ProviderPayment` | Idempotent on `request.idempotence_key`. |
| `fetch_payment(*, merchant, provider_ref) -> ProviderPayment` | The only answer a money decision is made on. |
| `capture_payment(*, merchant, provider_ref, amount_minor, currency, idempotence_key)` | For `ProviderPayment.awaiting_capture`. |
| `refund_payment(*, merchant, provider_ref, amount_minor, currency, idempotence_key) -> ProviderRefund` | Idempotent on the key (the refund row id). |
| `fetch_refund(*, merchant, provider_ref) -> ProviderRefund` (since 0.26.1) | Re-read one refund; `ProviderRefund.payment_ref` names its payment. What a pending refund is finalised on. |
| `verify_callback(*, body, headers, source_ip) -> CallbackVerdict` | Transport check + which object; never a money decision. |

A callback about a refund sets `CallbackVerdict.refund_ref` (the provider's
refund id; `provider_ref` then names its payment). `ProviderRefund.status`
uses `pending | succeeded | failed` (`canceled` / `cancelled` / `rejected`
also read as failed); `reason` carries the provider's reason.

Raise `ProviderUnavailable` for anything that is not the provider's answer
(transport, 5xx, 429, credentials, unreadable body) — the payment keeps its
status; `ProviderRejected` for the provider's refusal of the request (the
payment fails with `provider_rejected:<code>`; on a re-submit, see below).

Billing re-submits an unanswered create (payment or refund) with the same
key. `create_payment` and `refund_payment` must be idempotent on the
supplied key for at least that re-submit window (23 h; for a payment,
`PAYMENT_POLL_GIVE_UP_SECONDS` if shorter): a replay returns the object
the key already made, never a refusal. An adapter that raises
`ProviderRejected` for a re-submit breaks that contract; billing then
cannot tell a refusal from "the key is taken" and flags the payment
`resubmit_rejected` instead of failing the row (a person checks the
provider by our id). The request an adapter builds must
not depend on mutable `merchant.options` in a way that changes the body
between submits of one intent; the desk comparison does not cover
`options`.

### State machine

`created → pending → succeeded | failed | cancelled | expired`
(`payments.ALLOWED_TRANSITIONS`). Every reported status is recorded in
`PaymentStatusChange`, applied or not. An open status after a terminal one is
reordering (`stale`, ignored). Contradictions raise `needs_review` with
`review_reason` and emit `payment.needs_review` (never `payment.completed`),
once per distinct reason; the fact carries the reason that raised it.

`review_reason` on the row shows one reason, by
`payments.REVIEW_PRECEDENCE` (highest first): `amount_mismatch`,
`currency_mismatch`, `recipient_mismatch`, `held_amount_mismatch`,
`refund_amount_mismatch`, `repeat_reference_payment`, `status_after_success`
(money contradictions), then `desk_unreachable`, `poll_gave_up`,
`resubmit_rejected`, `late_success`, `late_submit`, `desk_changed`. A new
reason replaces the row's only when it ranks higher; a reason billing does
not know (a host's) is never replaced. The history (`PaymentStatusChange`)
keeps every reason. `desk_changed` clears itself when the desk matches and
nothing higher holds the slot; `desk_unreachable` when a measurement
through the desk leaves no object carrying desk evidence; `poll_gave_up` /
`resubmit_rejected` when a measurement finds what billing stopped measuring
(above) and no object carrying `poll_gave_up_at` remains; the others stay
until a person acts. When a reason leaves the slot, it falls back to the
highest reason still held in the episode (a stop still owed, a late
reason) or the review ends.

**Ending a review.** Every clear of the row's review slot emits
`payment.review_cleared` (`cleared_reason`, `cleared_by`: `measurement` —
a fetch ended `desk_unreachable`, `desk_changed`, `poll_gave_up` or
`resubmit_rejected`;
`desk_matched` — the desk matched again; `operator`), so a host never polls
the flag. A person ends a review with
`payments.resolve_review(payment, *, actor, note="")`: it clears
`needs_review` / `review_reason` and the evidence every object owes it by
(`Payment.desk_changed_at` and `poll_gave_up_at`, the desk evidence of its
pending refunds; a refund billing gave up stays out of the poll and no
longer owes this episode; a final row's callback-scheduled re-measurement
is dropped), writes a history row
(`review_resolved`, source `operator`, `PaymentStatusChange.actor` /
`.note`) and emits the fact with `actor` and `note`. It moves no money and
changes no status (a refund or a settlement is its own call); it raises
`payments.ReviewNotOpen` when the payment is not in review and `ValueError`
without an actor. Episodes restart at the resolution: a later measurement
that contradicts the record — the same contradiction measured again
included — raises the reason and its `payment.needs_review` anew.

A person closes a stuck open payment with
`payments.close_stuck_payment(payment, *, actor, note="")` (any posture;
not a mock control). It measures first — the provider object is fetched
through the payment's desk and applied by the usual rules, source
`operator` — and the row closes only when that answer is a final "not
paid" (`failed` / `cancelled` / `expired`, with the usual
`payment.failed` and the clearing of a `poll_gave_up` it settles); a
history row (`operator_closed`, source `operator`, `actor`, `note`)
records who closed it and why. Otherwise nothing is closed and
`payments.PaymentNotClosable` is raised with `reason`: `not_open` (final
already; nothing is asked), `no_provider_object` (an unanswered create:
it stays with the intent bound), `unmeasured` (provider, resolver or desk
unavailable), `not_final` (the provider still answers open), `paid` (the
provider took or holds the money; the success is applied as measured).
`ValueError` without an actor. `payments.RESUBMIT_WINDOW` (23h) is
public: the bound for re-sending a create or a refund with its key.

A stuck pending refund closes the same way:
`payments.close_stuck_refund(refund, *, actor, note="")` fetches its
provider refund object through the payment's desk (source `operator`),
applies the answer, and closes the refund only on a final "not refunded"
(`failed` / `canceled` / `rejected`): `payment.refund_failed`, the amount
refundable again, a cleared `poll_gave_up` / `resubmit_rejected` it owed,
and a history row on the payment (`refund_operator_closed`, source
`operator`, `actor`, `note`). Otherwise `payments.RefundNotClosable` (a
`PaymentNotClosable`) with `reason` `not_open`, `no_provider_object` (the
create never answered: nothing to fetch), `unmeasured`, `not_final` or
`refunded` (the payout is applied as measured).

A pending refund without a provider object that billing stopped measuring
— its re-send was rejected (`resubmit_rejected`), the provider's
idempotence window passed, or an older release stopped it
(`poll_stopped`) — has nothing to fetch, and its amount stays reserved
until it is final. A person checks it at the provider (the provider's
refund carries our refund id as its idempotence key) and, when it paid
nothing out, records that:
`payments.record_refund_outcome(refund, *, actor, note="", outcome)`.
Nothing is asked. `outcome` is `"failed"` only
(`payments.REFUND_RECORDED_OUTCOMES`): the refund fails with
`payment.refund_failed` (`refund_reason` `operator_recorded`) and its
amount is refundable again. A payout is never recorded on a person's word:
money that went back has a provider object, and only a measurement of it
(`close_stuck_refund`, the refund callback, the poll) books it — such a
refund stays pending and its payment in review. A `resubmit_rejected` /
`poll_gave_up` / `desk_unreachable` the refund owed clears when no other
object owes it (`payment.review_cleared`, `cleared_by: operator`, with
`actor` and `note`), and a history row on the payment
(`refund_operator_recorded`, source `operator`, `actor`, `note`,
`provider_status` the outcome) records who decided. Refused with
`RefundNotClosable` `reason` `not_open`, `has_provider_object` (measure it
with `close_stuck_refund`) or `not_stopped` (billing still sends or
measures it); `ValueError` without an actor or for another outcome
(`succeeded` included).

An intent whose re-submit was rejected (`created`, no provider object,
`resubmit_rejected`, `poll_gave_up_at` set) is neither re-sent nor
expired, `close_stuck_payment` refuses it (`no_provider_object`), and its
reference claim refuses every other payer of the reference (`409
reference_not_payable`, `payment_in_progress`). A person who found no such
payment at the provider records it unpaid:
`payments.record_payment_outcome(payment, *, actor, note="", outcome)`,
`outcome` `"failed"` or `"cancelled"` (`payments.PAYMENT_RECORDED_OUTCOMES`).
Nothing is asked. The payment ends so (`status_reason`
`recorded_by_operator`, `payment.failed`), releases its claim — the next
payer goes through — and clears the `resubmit_rejected` it owed
(`payment.review_cleared`, `cleared_by: operator`); a history row
(`operator_recorded`, source `operator`, `actor`, `note`,
`provider_status` the outcome) records who decided. The payment row is
locked before the claim is released (payment, then claim: the order the
next payer's claim check takes). A paid outcome is refused (`ValueError`):
a payment that took money has a provider object, measured by
`close_stuck_payment` / `refresh_payment` once a callback naming the
payment id ties it. Refused with `PaymentNotClosable` `reason` `not_open`,
`has_provider_object` (measure it with `close_stuck_payment`) or
`not_stopped` (billing still submits it or expires it at its bound);
`ValueError` without an actor or for another outcome.

When the provider does hold an object for such a payment (its first
submit created one and the answer was lost), recording it unpaid is wrong
— the provider may be taking the money. A person who found the object at
the provider attaches it:
`payments.attach_provider_object(payment, *, provider_ref, actor, note="")`.
Billing measures it first (`fetch_payment` through the payment's desk,
source `operator`) and ties it only when the object names this payment
(`metadata.payment_id`, which is also the idempotence key every submit
sends) and holds the payment's amount and currency. The measurement is
then applied as `refresh_payment` applies one, under the payment row lock
that the claim release follows (payment, then claim): final "not paid"
ends the payment and frees its reference, `succeeded` completes it, an
open object is polled on the usual path. The `resubmit_rejected` /
`poll_gave_up` the payment owed clears either way (`cleared_by:
operator`, with `actor` and `note`): the object is known now. A history
row `operator_attached` (source `operator`, `actor`, `note`,
`provider_status`) and a journal row (`PaymentProviderEvent`, event
`operator_attach`, the `provider_ref`, the actor in `reason`) record who
attached what; a refused attach is journalled too. Refused with
`PaymentNotClosable` `reason` `not_open`, `has_provider_object` (measure
it with `close_stuck_payment`), `unmeasured` (the provider, the merchant
resolver or the desk could not answer), `foreign_object` (the object names
another payment or none, or another account) or `amount_mismatch` (another
amount or currency); `ValueError` without an actor or a `provider_ref`.
Billing does not look for such an object by itself: the provider
interface fetches by the provider's id only, and a re-submit the provider
rejected is not repeated.

`payment.needs_review` carries `resolution` (`payments.REVIEW_RESOLUTION`):
`automatic` for `desk_changed` (clears by itself), `manual` for every other
reason (`desk_unreachable` also clears when a measurement through the desk
arrives, for example in the polling tail; `poll_gave_up` /
`resubmit_rejected` when a measurement finds the object, but nothing
schedules one once billing gave up).

`funds_captured` (`payments.funds_captured`; on the payment resource and on
every reference-payment fact) is true when the provider was measured taking
the money: `status` is `succeeded`, which is set only from a fetched
provider success (a late one included) and is kept when a later answer
contradicts it. Per review reason: true for `late_success`,
`amount_mismatch`, `currency_mismatch`, `recipient_mismatch`,
`repeat_reference_payment`, `status_after_success` (the reference is
occupied by money while a person decides); false for
`held_amount_mismatch` (held, not captured) and `late_submit` (the late
object is not a success); `refund_amount_mismatch` is raised on a succeeded
payment (true; refunds are in `refunded_minor`); `desk_changed` /
`desk_unreachable` / `poll_gave_up` / `resubmit_rejected` read the recorded status — billing could not measure, so
false there means "not known to be captured", not "known absent".

| Reported | On | Result |
|---|---|---|
| succeeded, measured amount/currency/merchant differ (or amount not measured) | open | `succeeded` + `amount_mismatch` / `currency_mismatch` / `recipient_mismatch` |
| succeeded, another succeeded payment already paid one of the references | open | `succeeded` + `repeat_reference_payment` (opt out per type: `allow_repeat_payments`) |
| succeeded | failed / cancelled / expired | `succeeded` (the money is real) + `late_success` |
| anything but succeeded, first answer | expired as `provider_unconfirmed` | stays `expired` + `late_submit`; polled until the object is final (horizon, then the tail) |
| (no final answer) | open or late row, pending refund, at the end of its polling tail | unchanged + `poll_gave_up` (until a measurement finds it final) |
| (re-submit rejected) | intent whose earlier submit went unanswered; pending refund re-sent | unchanged (not failed, not expired, not re-sent) + `resubmit_rejected` |
| (no call made) | open or late row, the live desk differs for longer than the grace period | unchanged + `desk_changed` (information; resumes and clears on a match) |
| (no call made) | an object carrying desk evidence (a mismatch seen, not measured through the desk since) reaches its horizon: open or late row at its give-up (it goes on in the tail); intent expiring after a mismatch held back a re-submit, none sent since; a final row's callback-scheduled re-measurement at its horizon; a refund that stops | + `desk_unreachable` (until a measurement through the desk leaves no owner) |
| failed / cancelled / expired | succeeded | stays `succeeded` + `status_after_success` |
| held for capture at another amount | open | stays `pending`, not captured, `held_amount_mismatch` |

### Events

All carry `payment_id, user_id (payer), scope_key, status, amount_minor,
amount_cents, amount (decimal string), currency, method, provider,
provider_ref, items[{reference_type, reference_key, amount_minor, amount,
description, facets}], created_at, test, simulated, recipient_name, desk_ref,
funds_captured`
(+ `reference_type` / `reference_key` when there is exactly one item).
`recipient_name` and `desk_ref` come from the payment row's snapshot, and
`funds_captured` from its recorded status; refund facts take all three
from the refunded payment.

| Event | When | Extra |
|---|---|---|
| `payment.completed` | → `succeeded` with everything matching | — |
| `payment.failed` | → `failed` / `cancelled` / `expired`, measured, or an intent without a provider object recorded unpaid by a person (`record_payment_outcome`, Unreleased) | `reason` (provider's word) |
| `payment.needs_review` | a review reason the payment did not have before in this episode (`desk_changed`: per episode, at most once per 24 h) | `review_reason` (the reason raising it), `resolution` (`automatic` / `manual`), `provider_amount_minor`, `provider_currency` |
| `payment.review_cleared` (Unreleased) | a reason left the review slot, on every path | `cleared_reason`, `cleared_by` (`measurement` / `desk_matched` / `operator`), `actor` + `note` for `operator`; `needs_review` / `review_reason` describe the row after the clear |
| `payment.refunded` | a refund succeeded at the provider — once per refund, whichever measurement saw it first (create answer, re-fetch after the refund callback, polling) | `refund_id`, `refund_amount_minor` (measured), `refunded_minor` |
| `payment.refund_failed` (since 0.26.1) | a refund ended without money going back: refused at create, measured `canceled`/`failed` later, or recorded `failed` by a person (`record_refund_outcome`, Unreleased; `refund_reason` `operator_recorded`) | `refund_id`, `refund_amount_minor` (asked), `refunded_minor`, `refund_status`, `refund_reason` |

Pending refunds are finalised from the provider's refund object only: the
refund callback is re-fetched (`fetch_refund`, the body is never read for
status or amount), and `poll_payments` re-measures pending refunds (back-off:
half the refund's age between looks, within the poll interval bounds, kept
in `PaymentRefund.next_check_at` after the first look; a refund whose create
answer was lost is re-sent with its key inside the idempotence window, one
never sent at any age). Past
`PAYMENT_POLL_GIVE_UP_SECONDS` a refund enters the polling tail and at its
end flags its payment `poll_gave_up` (with `desk_unreachable` on the payment
when the refund carries desk evidence; see "Polling never stops silently").
A refund measured for another amount raises `needs_review`
(`refund_amount_mismatch`).

The reference owner settles on `payment.completed` and records the outcome
with `record_settlement(payment_id, "settled" | "needs_review", reason)`; on
`payment.needs_review` it records `needs_review`. Billing's own receipt
subscribers skip facts that carry `payment_id`.

### HTTP

| Route | Who | What |
|---|---|---|
| `GET payments/options?scope_key=` | signed in | `{available, reason, methods, recipient_name, currency, test}` |
| `POST payments/quote` | signed in | server total + per-item verdicts, availability, methods |
| `POST payments` | signed in | create/resume; 201 new, 200 same key (an intent another call is still submitting answers `status: created`, `confirmation: null`); 409 `payment_amount_changed` / `reference_not_payable` (a quote refused an item: `params.items`; another payment holds a reference: `params.reason` `payment_in_progress` \| `paid`) / `payments_unavailable` / `idempotency_key_reused`; 502 provider did not answer (retry with the same key); 503 quote unavailable |
| `GET payments` | signed in | own payments; filters below |
| `GET payments/{id}[?refresh=true]` | payer or view capability | detail; `refresh` measures the provider first (throttled) |
| `GET payments/scope?scope_key=` | view capability | filters `status`, `method`, `settlement_status`, `created_from`, `created_to`, `min_amount_minor`, `max_amount_minor`, `payer_id`, `reference_type`, `reference_key`, `facet=key:value` (repeatable), `needs_review`; `ordering` (`created_at`, `amount_minor`, `status`, `succeeded_at`, `-` for desc); `limit`/`offset` |
| `POST payments/{id}/refund` | refund capability | `{idempotency_key, amount_minor?, reason?}`; 404 (not 403) to a caller who cannot see the payment, as `GET payments/{id}` |
| `POST payments/callbacks/{provider}` | the provider | 200 processed, 403 not from the provider, 503 measure later |
| `POST payments/{id}/mock`, `GET/POST payments/mock/{provider_ref}` | payer/staff; bearer link | prototype stage only, 404 otherwise |

### Checks and jobs

`E107`/`W107` a `MERCHANTS` entry on the mock outside / inside the prototype
stage; `E109` a merchant naming an unregistered provider or a reference type
without a quote; `E110` reference settings configured while
`BILLING_REFERENCE_PAYMENTS` is off; `E112` the axis is on and the beat
schedule has no `poll_payments`; `W110` (database check) open payments
or pending refunds while the axis is off; `W111` (database check) pending
refunds an older release stopped polling (`last_error = "poll_stopped"`). `tasks.poll_payments` runs every
minute from `get_billing_beat_schedule()` (nothing while the axis is off); each payment
carries its own `next_check_at` (backoff), one run is bounded and logs
`handling N, budget S` and its report (`tail_due` / `tail_checked` count
the polling tail).

The whole surface above is mounted only while `BILLING_REFERENCE_PAYMENTS` is
on (off by default since 0.29.0) — see "Route axes" below.

### A host that sells no credits (since 0.26.1)

A host that uses billing only for reference payments writes

```python
STAPEL_BILLING = {"PAYMENT_PROVIDER": None, ...}
```

(an explicit `None`; `PAYMENT_PROVIDER` is `no_env`, so no environment
variable can say it). Then `E104` does not apply, and every credit-purchase
entry point refuses with `501 error.501.credit_purchases_disabled` before any
provider is reached: `POST checkout`, `POST checkout/simulate`, `GET portal`,
`POST subscription/cancel`, `POST webhooks/stripe` (nothing journaled). In
Python, `services.get_provider()` and everything built on it
(`create_checkout_session`, `create_customer_portal`,
`cancel_provider_subscription`, `verify_stripe_signature`,
`reconcile_subscriptions`; the `billing_reconcile_subscriptions` command
exits with a CommandError) raise `CreditPurchasesDisabled`, a subclass of
`ProviderNotConfiguredError`, so an older call site still refuses. Wallets,
the ledger, holds, `GET subscription`, `GET products` and reference payments
work as usual. A host that sets nothing keeps the Stripe default and its
`E104`.

`ALLOW_UNCONFIGURED_PAYMENT_PROVIDER` is a different thing: an `ALLOW_*`
switch (readable from the environment) that makes an unconfigured Stripe
answer with fabricated sessions in any posture stage, reported by `W104`.
It is not the way to run without credits; it is kept as is in 0.26.x
because scaffolded `.env.local` files and consumer test settings rely on it
outside the prototype stage.

### Provider registry (`providers/registry.py`)

Every payment provider is resolved by NAME — `Merchant.provider`, the
callback route `payments/callbacks/{name}` and `REFERENCE_PROVIDERS` all name
a registry entry. Resolution: `REFERENCE_PROVIDERS` (host settings, dotted
path; the override seam) > adapters registered at runtime > built-ins
(`mock`, `stripe`).

A provider adapter is its own distribution, `stapel-billing-<name>`, and its
own Django app. It registers from `AppConfig.ready()` — the convention the
integration packages use with `stapel_integrations_core` — so a host enables
it by installing the package and adding the app to `INSTALLED_APPS`:

```python
class AcmePayConfig(AppConfig):
    name = "stapel_billing_acmepay"

    def ready(self):
        from stapel_billing.providers.registry import register_payment_provider
        register_payment_provider("acmepay", "stapel_billing_acmepay.provider.AcmePayProvider")
        from . import checks  # noqa: F401 — the adapter's own system checks
```

What lives with the adapter, never in this package: its settings namespace
(`STAPEL_BILLING_<NAME>`), its system checks, its wire models, its callback
transport check (`verify_callback`: signature or source networks), the
mapping of its statuses onto `ProviderPayment`, and its tests against a fake
of its API. The core knows none of its names. A provider class declares
`reference_payments = True` when it implements the calls above; a merchant
naming one that does not is `E109` at boot and unavailable at runtime
(`reason: provider_unsupported`). Registering a different class under a taken name raises (two
adapters claiming one name is a deployment error). Entry-point discovery was
not chosen: nothing in the workspace discovers optional integrations that
way, and `INSTALLED_APPS` keeps enabling an adapter an explicit host edit.

### Stripe: planned extraction (deprecation notice)

The Stripe provider (`providers/stripe.py`, the `[stripe]` extra — `stripe`
is NOT a hard dependency) is registered as the built-in `stripe` so that its
move is mechanical. Target: `stapel-billing-stripe`; this package keeps a
re-export shim at `stapel_billing.providers.stripe` for one minor with a
`DeprecationWarning`, and the `[stripe]` extra moves out. What the move
touches, and why it is not done in 0.26.0:

- Settings `STRIPE_SECRET_KEY`, `STRIPE_WEBHOOK_SECRET`,
  `STRIPE_WEBHOOK_HANDLERS`, and the `PAYMENT_PROVIDER` default (dotted path).
- The webhook endpoint and its journal model `StripeWebhookEvent`
  (migrations `0001`–`0010` in this app; moving it needs a
  `SeparateDatabaseAndState` hand-over so no table is dropped).
- `Subscription.stripe_customer_id` / `stripe_subscription_id` and their
  constraints, and the credit-purchase / subscription / invoice handlers in
  `services.py` and `webhooks.py`, which read Stripe payload shapes
  throughout: they need a provider-neutral event layer first.
- Boot checks `E101`–`E106`/`W101`–`W104` (key, webhook secret, provider
  configured, handler registry).

## Lock order (Unreleased)

The credit and plan lane (`services.py`) follows a set of **forbidden
edges**, not one total order. Within one transaction, after a row on the
left has been locked or written, a row on the right may not be locked or
written:

| After | Never | Why |
|---|---|---|
| a `Wallet` row | a `Subscription` row | the merge-versus-webhook cycle |
| a `CreditLot` or `CreditDebt` row | a `Wallet` row | the wallet lock is what serialises lots |
| a `ProviderGrant` of scope `invoice`, `checkout_session` or `plan_checkout` | a `Subscription` row | these claims are taken under the subscription lock |
| any of these rows | the account's advisory lock (`account_links.lock_accounts`) | an erasure takes it exclusively, a webhook and a merge shared, before the first row. PostgreSQL only; there is no account lock on MySQL |
| anything else of this lane | the `StripeWebhookEvent` row of the event being handled | it is taken first (`apply_stored_event`) |

Everything not listed is allowed, in particular wallet → grant for the
scopes `refund_fact`, `plan_bundle`, `clawback` and the notification scopes
(`_announce_charge_refund`, `grant_plan_bundle`). The reference-payment
lane (`payments.py`: payment → claim) shares no table with these rows.

Where the code takes the subscription first:

- `merge_wallets`: after the replay check, the subscription rows of both
  users (primary-key order), then `_merge_subscription`, then the wallets.
- `handle_checkout_completed`: when the plan branch can write the row (a
  known plan, a session that reconciles, no catalogue package), the row is
  created if missing and locked before the `checkout_session` claim. A row
  created there is deleted again on every exit of the handler that did not
  write it (a lost claim, a refusal).
- `_stamp_subscription_period`: locks the user's existing wallet before it
  updates lots; it never creates a wallet. A detached row (`user` NULL,
  after a merge) locks no wallet: it dates only lots in wallets without an
  owner, as before.

Lock strength. The locks this module takes **first** on a subscription row
(`_lock_subscriptions_of`) are `select_for_update(no_key=True)`, so they do
not block foreign-key inserts into `CompPeriod`. Later writes in the same
transaction can still raise the row to `FOR UPDATE` strength: the
`update_or_create` of `handle_checkout_completed` reads with a plain
`FOR UPDATE`, and moving `user` in `_merge_subscription` and in erasure
updates a unique key. While those transactions run, a `CompPeriod` insert
for that row waits.

**Enforcement.** `tests/lock_order.py` is a runtime recorder installed by
`conftest.py` on PostgreSQL: an `execute_wrapper` labels every locking
statement (`SELECT … FOR [NO KEY] UPDATE`, `UPDATE`, `INSERT`, `DELETE`,
with the grant `scope`), the outermost atomic block opened by the code under
test is one transaction, and a forbidden edge fails the test that took it.
The session prints `checked N transactions` and fails when the recorder was
armed and `N` is 0; on SQLite it prints `NOT ARMED`. CI runs the whole
suite on PostgreSQL. It cannot see:

- paths no test runs on PostgreSQL, and fixtures (only a test's call phase
  is recorded);
- statements of code that opens no atomic block of its own: they run in
  the test case's transaction (or, in production, a caller's) and are not
  attributed to any recorded transaction;
- anything but the first touch of each table: an edge is "table A first
  touched before table B first touched", so a later lock of another row of
  an already touched table adds no edge, and the order inside one
  statement is not checked;
- raw SQL outside Django cursors, shared (`KEY SHARE`) locks, and locks
  host code takes around billing calls.

The duplicate-subscription claims (scopes `duplicate_subscription*`, below)
are inserted after every write to the subscription row in their
transaction. The recorder does not list these scopes and labels them
`grant:?`, which it treats like an `invoice` claim: a subscription write
after one fails the test.

## Duplicate subscriptions (Unreleased)

A user's `Subscription` row names one provider subscription. A second one
can still be paid for (a session opened before the first existed, an older
pod during a rolling deploy). From 0.29.1 the customer receives what that
session paid for, at most one of the two goes on renewing, and nothing
depends on a person acting first.

**Routing.** `_resolve_local_subscription` finds a subscription's row by id;
by customer (route 2) and by `metadata.user_id` (route 3) only a row that
names no subscription or this one. A row naming another subscription
belongs to that one, so the events of a second subscription never overwrite
or cancel it. The plan checkout sets `subscription_data.metadata =
{user_id, plan}` (Stripe adapter); the two ship together. Events of a
recorded duplicate are acknowledged and dropped, not parked.

**The provider clock belongs to a subscription.** The staleness test of a
checkout applies only when the row already names the session's
subscription. When the row starts naming another one, status is written
`active`, `last_provider_event_at` is set to the checkout event's own
`created`, the previous subscription's `cancel_at_period_end`,
`cancelled_at` and period are cleared, and the period comes from the
parked measurement. A `prepare` step never writes the clock.

**Measurement.** `measure_subscription(id) -> SubscriptionMeasurement`:
`outcome` is `measured`, `missing`, `unavailable` (a retry may measure it)
or `unsupported` (`fetch_subscription` raises `NotImplementedError`; no
retry will); it never raises for a provider failure, never writes, and
answers `unavailable` inside a database transaction without calling the
provider. `missing` changes no row by itself. `reconcile_subscriptions` is not used by these decisions and is
unchanged.

**The checkout (`handle_checkout_completed.prepare`, no transaction).** Only
when the buyer's row names a non-empty subscription other than the
session's, both are measured. `unavailable` for either, or `missing` for
the session's own, raises `SubscriptionNotMeasured`: the event stays
unprocessed with that error and is redelivered. The session's measured
period is parked (`PendingSubscriptionPeriod`, stamped with the event's
`created`). The handler reads the measurements of this event only; called
without its `prepare` in that case, it raises. `unsupported` does not
raise (no redelivery would measure it): the handler adopts the session's
subscription onto the row and grants it; a row whose status is already
`cancelled` or `incomplete_expired` gets no review, any other row's
subscription is recorded as the loser (rule `unmeasured`) and cancelled
without a measurement.

**The decision (the handler's transaction, row locked first).**

| Row's subscription, measured | Session's subscription | Result |
|---|---|---|
| missing, `canceled`, `incomplete_expired`, or set to end at period end | any | adopt the session's (clock rule above); no review |
| renewing | set to end, or ended | keep the row; grant the session; no review |
| renewing | renewing | **duplicate** |

A duplicate: the session's bundle is granted once (`SUBSCRIPTION_BONUS`,
`metadata.stripe_subscription_id` = the session's subscription,
`duplicate_of` = the other one, `duplicate_of_plan` = its plan), its lot
dated with the session subscription's measured period end;
`payment.completed` as for any plan payment. Which one stays on the row:

- one is paid (`active`, `trialing`) and the other is not (`past_due`,
  `unpaid`, `incomplete`, `paused`): the paid one, before every rule below
  (rule `paid_over_unpaid`);
- both plans in the catalogue, same currency: the higher `price_cents`;
  equal price: the newer (provider `created`; when it cannot tell, the
  session's);
- different currencies: the newer;
- a plan the catalogue no longer has loses; both unknown: the newer.

Known limits: the catalogue price is compared, not what is charged (a
trialing or discounted plan counts at its list price); a host whose ladder
is not ordered by price gets the price rule until `PLAN_CHANGE_DIRECTION`
(0.30.0); only monthly plans exist, other intervals would need
normalising.

Then, in the same transaction and after the row is written: the review row
(`ProviderGrant`, provider `local`, scope `duplicate_subscription`,
`external_id` = the loser), the fact `subscription.duplicate_detected`
(`session_id`, or `invoice_id` when found at a renewal; emitted with
`key=user_id`, which is the outbox partition, not a dedupe key: the review
row's unique claim is what makes the fact once per loser) and, after
commit, the cancel.

**The cancel is durable.** After commit the loser is measured, then
`cancel_subscription` (cancel at period end) is called; success, or a
loser already ended, missing or set to end, writes scope
`duplicate_subscription_cancelled`. A failure is logged. The hourly task
`tasks.settle_plan_checkouts` (beat entry `billing-settle-plan-checkouts`)
retries every review row without that confirmation; with nothing to do it
is one indexed query. `get_billing_beat_schedule()` includes the entry
unless you pass `plan_checkouts=False`. Contract: schedule factories read no
settings. W113: a
beat-driven host that sells plans without the entry. A provider that
cannot measure (`unsupported`) gets the cancel without a measurement.

**A resumed loser.** The `invoice.paid` `prepare` of a recorded loser, and
(after commit) each of its own `customer.subscription.*` events, measure it
whether or not its cancel is confirmed. Measured renewing although
confirmed (the customer resumed it in the provider's portal): ERROR, the
`duplicate_subscription_cancelled` and `_resolved` rows are deleted (the
review is open again, W112 counts it) and the cancel is sent again; a
failure is left to the hourly task. A provider that cannot measure sends
no second cancel for a confirmed loser, so a cancel's own event never
answers with another cancel.

**Renewals of a duplicate.** `invoice.paid` for a subscription no row names
is attributed by a ledger row that names it (as its own or as
`duplicate_of`), else by the subscription metadata on the invoice. It is
booked as a zero-credit `SUBSCRIPTION_BONUS` row and `payment.completed`;
nothing is granted. A subscription not recorded yet is measured by the
`prepare` (`unavailable` raises, the invoice is redelivered): renewing, it
is recorded (fact rule `unattached_renewal`; `unmeasured` when the provider
cannot measure), the row carries `duplicate_subscription: true` and the
cancel follows after commit; ended, missing or set to end, it is a late
payment of a subscription a purchase replaced and only the money is booked
(no review, fact or letter). An invoice nobody can be attributed keeps the
0.29.0 ERROR.

**Refunds of a duplicate open no debt.** A `charge.refunded`,
`credit_note.created` or `charge.dispute.created` whose grant row names a
recorded duplicate (`metadata.stripe_subscription_id`) claws back what is
unspent and books the spent part as forgiven (`forgiven_spent`,
`forgiven_reason: duplicate_subscription`) instead of opening a
`CreditDebt`. A dispute is included: for a duplicate it is the customer's
answer to being charged twice. `claw_back_grant(..., suppress_debt=True)`
is the switch.

**Telling the customer.** `actions.handle_duplicate_subscription_notification`
sends `billing.duplicate_subscription` once per loser found at a paid
checkout (send-once claim, provider `notify`, scope
`notify_duplicate_subscription`) with `kept_item_name`, `loser_item_name`
and `manage_url` when known: which plan continues and that the other one's
renewal is being turned off. It promises no refund (returning the overlap
is a person's step until S3) and claims no credit. A host that replaces this
subscriber sends its own. A duplicate found at a renewal (fact without
`session_id`: rule `unattached_renewal`, or `unmeasured` from an invoice)
gets no letter and no claim — that payment granted nothing and there may be
no plan that continues — and is left to a person by its review row and
ERROR line.

The type is delivered by stapel-notifications >= 0.34.2;
0.34.1 and older accept the request on the bus and drop it. The claim is
therefore taken only when that cannot happen in this process: when
stapel-notifications is importable here and its `registered_types()` lacks
the type, nothing is claimed or sent (ERROR) and W114 fires at `manage.py
check`. After the upgrade, `manage.py billing_request_duplicate_notices
[--dry-run]` requests every letter still owed (a checkout-found duplicate
with no claim), under a fresh claim, so a second run requests nothing.
When stapel-notifications runs as another service this process cannot see
its registry and the claims were taken: pass `--requested-before <when the
upgrade went live>` (a past moment) to request those again, once. Every
request for one letter carries `dedup_key = billing.duplicate_subscription:<loser>`,
so stapel-notifications delivers at most one per window
(`DEDUP_DEFAULT_TTL`, 24 h by default). Its intake claims the key before it
looks the type up, so a request it dropped holds the key for that window:
re-request at least one window after the dropped requests. With
stapel-notifications 0.34.3 and later the wait is not needed: they free
the key when nothing was delivered (the minimum stays 0.34.2).

**What a person does.** `manage.py billing_report_duplicate_subscriptions
[--json] [--offline] [--dry-run]` (read-only) lists: subscription ids on a
user's plan ledger rows that differ from the row's; parked periods no row
names; recorded duplicates with whether the cancel is confirmed and the
review resolved; rows detached from their user that still name a
subscription; and webhook events left unprocessed with an error. Unless
`--offline`, each candidate is measured. Then:

1. refund the overlap (the duplicate's payments) in the provider's
   dashboard; for an orphan from before 0.29.1 call
   `services.record_duplicate_subscription(id, actor=..., note=...)` first,
   so the refund opens no debt and the hourly task cancels it;
2. `services.resolve_duplicate_subscription(id, actor=..., note=...)`
   closes the review (it records a person's word, logged with the actor's
   id and the note; `actor` is a user or user id, an e-mail address is
   refused; it measures no refund);
3. W112 (a database check: `migrate`, `check --database`) counts reviews
   not resolved.

The review lives in `ProviderGrant` rows until 0.30.0 adds a table; no
migration in 0.29.1.

## Plan checkout (Unreleased)

`services.create_checkout_session` with a `plan` (never a `package`) runs
in four phases. Every caller and every host subclass of `CheckoutView`
inherits it; the view maps `services.PlanCheckoutRefused` to
`409 error.409.plan_not_purchasable` with `params` `{reason, plan, status,
current_period_end, resolution}` and `Retry-After` for `retry`.

| Phase | Transaction | What happens |
|---|---|---|
| 0 | none | The row is read. Live, paid, not set to end, `active`/`trialing` with a future period end: refused (`subscription_active`, `none`). Live, paid, not set to end, any other status or period: `measure_subscription`; measured renewing refuses (`active`/`trialing` → `subscription_active`, else `payment_past_due` with `manage_payment`, or `cancel_first` when the row has no provider customer; a measured status the library does not know counts as live and is logged at ERROR). Every other outcome (`missing` with a WARNING, `unavailable`, any outcome added later) proceeds. Nothing is written. |
| 1 | one, `payments._with_lock_retry` | `get_or_create` the row, lock it `select_for_update(no_key=True)` under `payments._short_lock_wait` (`PAYMENT_CLAIM_LOCK_TIMEOUT_MS`). The trusted verdict of phase 0 refuses again. INSERT the lease (`ProviderGrant`, provider `local`, scope `plan_checkout`, `external_id` = user id) in a savepoint; a holder younger than `CHECKOUT_LEASE_SECONDS` refuses `checkout_in_progress` (`Retry-After` = what is left of it), an older one is deleted and the INSERT runs once more. Session rows (scope `plan_checkout_session`, `"<user id>:<session id>"`) older than the session lifetime plus 10 minutes are deleted; the rest are read. Two losses of the lock wait: `checkout_in_progress`, nothing written. |
| 2 | none | Each recorded session: `expire_checkout_session`. `expired`/`already_expired`/`missing`: its row goes in phase 3. No answer (any exception): the row stays, the new session is created anyway. `paid`: no session is created, the lease and the confirmed rows are deleted, `checkout_in_progress`. Then `create_checkout_session`; a provider with `checkout_session_options` gets `idempotence_key` = `plan-checkout:<lease id>:<sha256(plan, success_url, cancel_url)[:16]>` and `expires_in_seconds` = `CHECKOUT_SESSION_TTL_SECONDS` (None: the provider's default). A failed create deletes the lease and re-raises. |
| 3 | one, same wrappers | Lock the row; delete the lease by its id and the confirmed rows; INSERT the new session's row (skipped with an ERROR when it would not fit 255 characters). The lease already gone (collected as stale), the row renewing meanwhile, or two lost lock waits: the new session is expired after the transaction and the answer is `checkout_in_progress`; its URL is never returned. |

The intent key lives for one request: the lease row is committed before
the provider is asked and its id is in the provider key, so a transport
retry inside phase 2 gets the same session. There is no replay across
requests; a second click creates a new session and expires the first.

**One provider call per user at a time, for requests faster than the
lease.** `CHECKOUT_LEASE_SECONDS` defaults to 300: one call takes up to
~242 s at stripe-python 11 (3 attempts x 80 s timeout, plus backoff),
and phase 2 expires each open session before the create, each expiry a
call of its own. A request still in phase 2 when its lease ages out has
it collected by the next request, which creates its own session; the slow
request then finds its lease gone in phase 3, expires the session it
created and answers `checkout_in_progress` without its URL.

`checkout.session.completed` of a plan deletes that session's row (the
grant never depends on it). A user's next plan checkout deletes their stale
lease and leaves session rows past the lifetime alone; `erase_subject`
deletes the user's rows of both scopes. The rest is done by
`services._drop_abandoned_plan_checkout_rows()`, run hourly by
`tasks.settle_plan_checkouts` (beat entry `billing-settle-plan-checkouts`)
after its duplicate retries. It deletes stale leases, and asks the provider
(`checkout_session_state`, at most 200 per run) about sessions past the
lifetime: an expired or applied one goes; a paid one without an applied event
stays and is counted in an ERROR line, because an erasure has to know of it;
one the provider does not know, or cannot read, goes after 30 days. Three
queries when there is nothing to do, on a host that sells no plans too.

**Transactions.** `CheckoutView` opts out of `ATOMIC_REQUESTS` (its own
`as_view`, like `StripeWebhookView`). Called inside a caller's transaction
the service works and logs a WARNING (the blocks a test case opens do not
count): the provider is called inside that transaction, and the lease and
row lock are held until it ends, so a concurrent checkout of the same user
waits on the row lock and is refused after the lock timeout. 0.30.0 raises
`ProviderCallInTransaction` instead.

**Imported from `payments.py`.** `_with_lock_retry`, `_short_lock_wait`,
`PaymentBusy` are underscore-private there, so the plan checkout reads
`PAYMENT_CLAIM_LOCK_TIMEOUT_MS`. 0.30.0 moves them to a neutral module.

**Lock order.** Phase 1 and 3 take the subscription row first, then the
grant rows; the `plan_checkout_session` scope is not forbidden before a
subscription row (the webhook deletes its row after the subscription
write). The recorder sees these phases on PostgreSQL.

**Provider seam.** `checkout_session_options: bool = False` and
`expire_checkout_session(session_id) -> "expired" | "already_expired" | "missing" |
"paid"` (raise `ProviderUnavailable` when there is no answer; the base raises
`NotImplementedError`, so the older session stays on record until its
lifetime ends). `StripeProvider`: `Session.expire`;
a 4xx refusal (other than 401, 403, 409, 429) is measured with
`Session.retrieve`: `expired` → `already_expired`, `resource_missing` →
`missing`, any other 404 raises, anything else or an unreadable session →
`paid`.

**Left open until 0.30.0** (lease columns, replay). The safeguard of
"Duplicate subscriptions" handles a second payment in each case:

- an expiry that got no answer: two payable sessions until the next
  checkout of the user retries it, or the session's lifetime;
- sessions opened by an older release (no row): payable for their
  lifetime after the last old process stops;
- a checkout let through unmeasured (phase 0): the outage;
- a session whose id does not fit its row (over 255 characters with the
  user id): not expired by the next checkout;
- a session completed while its row stays (its webhook not yet delivered,
  or handled by an older release): the user's next plan checkouts answer
  `checkout_in_progress` until the webhook deletes the row, at most for the
  session lifetime plus 10 minutes;
- a request slower than `CHECKOUT_LEASE_SECONDS`, or one whose provider
  answer was lost, leaves a provider session whose URL nobody received;
  it is expired when the request learns it (phase 3) and otherwise ends
  with its lifetime;
- a cancel-pending subscription adopted over and then resumed in the
  provider's portal charges again with no row naming it; it is found at
  its next renewal (one renewal is charged first).

## Route axes (since 0.29.0)

Each block of the URLconf is mounted through
`stapel_core.django.surface.gated_urls` by a factory in `urls_v1.py`
(re-exported from `stapel_billing.urls`). A block whose axis is off does not
exist: 404, absent from the OpenAPI schema, reported `false` by
`GET v1/capabilities`. The axes are booleans in `STAPEL_BILLING` (or flat
settings), never read from the environment.

| Block (factory) | Routes | Axis | Default |
|---|---|---|---|
| `wallet` (`get_wallet_urls`) | `wallet`, `wallet/transactions` | `BILLING_CREDITS` | on |
| `checkout` (`get_checkout_urls`) | `checkout`, `checkout/simulate` | `BILLING_CREDIT_PURCHASES` (needs `BILLING_CREDITS`, `E111`) | on |
| `stripe_webhook` (`get_stripe_webhook_urls`) | `webhooks/stripe` | `BILLING_STRIPE_WEBHOOK` | on |
| `internal_api` (`get_internal_urls`) | `internal/debit` | `BILLING_INTERNAL_API` | on |
| `reference_payments` (`get_reference_payments_urls`) | every `payments/...` route, incl. callbacks and the mock driver | `BILLING_REFERENCE_PAYMENTS` | **off** |
| `catalog` (`get_catalog_urls`) | `products` | always on: the public price list | — |
| `subscriptions` (`get_subscription_urls`) | `portal`, `subscription`, `subscription/cancel` | always on: a subscriber keeps a way to see and end what they pay for | — |
| `error_keys` (`get_error_keys_urls`) | `error-keys/` | always on: the translation collector's registry | — |
| `capabilities` (`get_capabilities_urls`) | `capabilities` | always on, public | — |

A host assembling its own URLconf calls the factories under its own `v1/`
prefix; `enabled=True/False` overrides the axis (a block forced on against its
axis is `stapel_core.surface.W001` at boot). The comm Functions
(`billing.debit`, `billing.credit`, `billing.check_entitlement`) and the admin
registrations are not routes and are not gated.

`GET v1/capabilities` (public, unauthenticated) answers from the same flag
tuples the URLconf is gated by:

```json
{"credits": {"wallet": true, "purchases": true}, "webhooks": {"stripe": true},
 "internal_api": true, "reference_payments": false, "mock_driver": false,
 "cancel_survey": {"enabled": false, "required": false, "reasons": [],
                   "comment_required": false, "comment_min_length": 0,
                   "comment_max_length": 2000}}
```

`cancel_survey` is described under "Cancellation survey" below.
`mock_driver` is true while reference payments are on and the deployment is in
the prototype posture stage (the mock routes answer there only).

`get_billing_beat_schedule()` includes the `billing-poll-payments` entry
unless you pass `reference_payments=False`; the task does nothing while
`BILLING_REFERENCE_PAYMENTS` is off. The factory reads no settings.
`E112` reads `settings.CELERY_BEAT_SCHEDULE` only: a schedule kept
in the database (django-celery-beat's `DatabaseScheduler`) or in the host's
own cron is invisible to it, so such a host checks there that
`stapel_billing.tasks.poll_payments` runs every minute.

System checks: `E110` (`MERCHANTS` / `MERCHANT_RESOLVER` / `REFERENCE_TYPES` /
`REFERENCE_PROVIDERS` configured, axis off — the fix is
`STAPEL_BILLING["BILLING_REFERENCE_PAYMENTS"] = True`), `E111` (purchases
without the wallet), `E112` (axis on, a beat schedule without `poll_payments`),
`W110` (database: open payments or pending refunds with
the axis off), `W111` (database: pending refunds stopped as `poll_stopped`
by an older release, axis on or off). System checks run on `manage.py` commands (`check`, `migrate`
unless `--skip-checks`, `runserver`), not when gunicorn, uvicorn or a celery
worker starts a process: `E110` is also logged at ERROR from
`AppConfig.ready()` (`stapel_billing.E110: …`, `checks.log_boot_errors`),
and the process starts. Run `manage.py check --database default` in the
deploy to see the rest.

The suite and `make contract` run with every axis on
(`_codegen_settings.FULL_SURFACE`; `conftest.py` overlays
`SUITE_OPEN_DEFAULTS` so partial `STAPEL_BILLING` overrides keep reference
payments on); `tests/test_route_axes.py` reads the shipped defaults.

## Cancellation survey (Unreleased)

`POST subscription/cancel` can ask why (`cancellation.py`). Off by default:
the body is ignored and nothing is stored.

| Setting (`STAPEL_BILLING`) | Default | Meaning |
|---|---|---|
| `CANCEL_SURVEY` | `False` | The endpoint accepts, validates and stores an answer |
| `CANCEL_SURVEY_REQUIRED` | `False` | A cancel without a valid reason is refused |
| `CANCEL_SURVEY_REASONS` | `quality`, `price_or_limits`, `no_longer_needed`, `missing_features`, `technical_issues`, `switched_service`, `other` | The accepted codes in display order, each `[a-z][a-z0-9_]{0,63}`. The host's list replaces the default one; labels are the client's. Never read from the environment |
| `CANCEL_SURVEY_COMMENT_REQUIRED` | `False` | An answer needs a comment |
| `CANCEL_SURVEY_COMMENT_MIN_LENGTH` | `10` | The shortest comment, applied while a comment is required |
| `CANCEL_SURVEY_COMMENT_MAX_LENGTH` | `2000` | The longest comment, always applied |

`E117` refuses a survey nobody could answer (no codes, malformed or repeated
codes, unusable lengths) and a `_REQUIRED` flag without `CANCEL_SURVEY`. In a
process that ran no check such a configuration never blocks a cancel:
malformed codes are left out, and without a usable one the survey is off.

`GET capabilities` carries `cancel_survey` with every key in every state:

```json
{"enabled": true, "required": true, "reasons": ["quality", "other"],
 "comment_required": true, "comment_min_length": 10, "comment_max_length": 2000}
```

`reasons` is `[]` while disabled; `comment_min_length` is `0` while a comment
is not required, so a client compares the trimmed length with it as it is.

Body: `{"reason": "...", "comment": "...", "idempotency_key": "..."}`, each
optional in the schema. Lengths are counted in characters after trimming. A
refusal comes before the provider is asked, and nothing is cancelled:

| Key | When | `params` |
|---|---|---|
| `error.400.cancellation_survey_required` | no reason while one is required, or a comment without a reason | `reasons` |
| `error.400.cancellation_reason_invalid` | a code that is not in the list | `reasons` |
| `error.400.cancellation_comment_too_short` | a required comment below the minimum | `min_length` |
| `error.400.cancellation_comment_too_long` | a comment above the maximum | `max_length` |

While the survey is optional, a body without a reason and a comment cancels
and stores nothing.

- **Stored with the cancel.** After the provider confirmed, one transaction
  under the subscription's row lock marks the subscription, writes the
  `CancellationSurvey` row and emits `subscription.cancellation_surveyed`. A
  provider failure (502) stores nothing; the client sends the same body again.
- **A repeat is measured.** A cancel of a row already set to end reads the
  subscription at the provider (`services.measure_subscription`) before it
  answers, with the survey off too. The body is not read: nothing is demanded,
  a second answer is ignored, no row and no event is added.

  | At the provider | Answer | Effect |
  |---|---|---|
  | set to end, ended, or no such subscription | 200 | none; no cancel is sent |
  | renewing (a resume whose webhook was lost) | 200 | cancelled again; `cancelled_at` is the new time, the stored survey keeps the first one |
  | the adapter has no `fetch_subscription` | the cancel's own | the cancel is sent again (it is idempotent); `cancelled_at` stays |
  | the read failed | 502 | none |

- **The first answer wins.** Two first requests at the same moment may both
  reach the provider, where the second cancel changes nothing; the answer of
  the one that commits first is stored.
- **`idempotency_key`** (up to 255 characters, as on the payment endpoints) is
  stored with the answer. A replay is a repeat, by the table above, also when
  the row no longer says "set to end": after a resume it cancels again, and a
  row that missed the cancel is marked. The key marks one answer, not one
  provider call, so a client makes a new key for each cancellation and does
  not resend an old one after a resume. The same key with another answer is
  `409 error.409.idempotency_key_reused` unless the row is already set to end.
  A cancel without an answer stores no key.
- **The comment is personal data.** It is not in the event or in any log.
  A host reads it with `billing.get_cancellation_survey`; a copy it forwards
  elsewhere is beyond this module's export and erasure.
- **Retention.** Surveys are kept until the account is erased.

- **During an account closure** a confirmed cancel, a repeat included, is the
  customer's own: `account_closure.customer_cancelled` deletes the closure's
  `closure_renewal_*` rows before the subscription is marked, so a cancelled
  closure does not resume it. If they cannot be deleted the answer is 502 and
  a retry does it. A repeat stores no survey here either: the closure already
  set the row to end.

**Only this endpoint asks.** The provider's customer portal and dashboard,
webhooks, dunning, a duplicate subscription the library cancels, admin edits
and an account closure or erasure are not gated and store no survey. A host
that needs the survey to be unavoidable must disable cancellation in the
provider's portal configuration itself; nothing here can check that.

## Extension points (fork-free)

### Settings — `STAPEL_BILLING` namespace (`conf.py`)

`billing_settings = AppSettings("STAPEL_BILLING", ...)` from `stapel_core.conf`.
Resolution order per key: `settings.STAPEL_BILLING[key]` → flat Django setting of the
same name → environment variable → default. All keys are read **lazily at call time**
(never frozen at import); caches invalidate on `setting_changed`.

Two rules the boolean keys and `PAYMENT_PROVIDER` add to that order:

* **Environment values are text, not truth.** An env var arrives as the string an
  operator typed, and `bool("false")` is `True`. The default-off switches
  (`ALLOW_*`) are on only for `1` / `true` / `yes` / `on`; the default-on gate
  (`STRICT_CHECKOUT_RECONCILIATION`) is off only for `0` / `false` / `no` / `off`,
  so a stray or empty value cannot open a hole in either direction. A Python `bool`
  in `settings.STAPEL_BILLING` is used as-is.
* **`PAYMENT_PROVIDER` is `no_env`.** It names the class that handles money; the
  name is generic enough that a same-named variable in a shared pod could swap it.
  It resolves from `settings.STAPEL_BILLING`, a flat Django setting, or the default
  — an environment variable is ignored.

| Key | Default | What it customizes |
|---|---|---|
| `PAYMENT_PROVIDER` | `"stapel_billing.providers.stripe.StripeProvider"` | The payment backend. In `import_strings` — resolved via `import_string`, must be a `PaymentProvider` subclass (enforced by `get_provider()`). An explicit `None` = this host sells no credits (see **A host that sells no credits**). |
| `STRIPE_SECRET_KEY` | `""` | Stripe API key for the default provider (read lazily per call). Empty means the provider is **unconfigured**: checkout/portal/cancel refuse (502) and boot check `stapel_billing.E104` fails. |
| `STRIPE_WEBHOOK_SECRET` | `""` | Stripe webhook signature secret (read lazily per call). |
| `CREDIT_PACKAGES` | `catalog.DEFAULT_CREDIT_PACKAGES` (starter/standard/bulk) | One-off credit package catalog. List of dicts or `CreditPackage` instances. |
| `PLANS` | `catalog.DEFAULT_PLANS` (free/pro/team/enterprise) | Subscription plan catalog. List of dicts or `PlanCatalogEntry` instances. |
| `CHECKOUT_SUCCESS_URL` | `""` | Fallback Stripe Checkout success redirect when the request carries none. Empty → derived from the flat `FRONTEND_URL` setting/env (`{FRONTEND_URL}/billing/success`); with neither configured the request fails with `error.400.redirect_url_not_configured`. |
| `CHECKOUT_CANCEL_URL` | `""` | Same resolution for the cancel redirect (`{FRONTEND_URL}/billing/cancel`). |
| `PORTAL_RETURN_URL` | `""` | Same resolution for the customer-portal return URL (`{FRONTEND_URL}/billing`). |
| `REDIRECT_ALLOWED_ORIGINS` | `[]` | Exact origins (`"https://app.example.com"`) a **request-supplied** `success_url` / `cancel_url` / `return_url` may point at, on top of the origins of the three fallbacks above and of `FRONTEND_URL`. Anything else is refused with `error.400.redirect_url_not_allowed` (`redirects.py`) — the provider renders the link, so an unchecked one turns checkout into a phishing hop. |
| `ALLOW_UNVALIDATED_REDIRECT_URLS` | `False` | Escape hatch: forward request-supplied redirect URLs unchecked. That is an authenticated open redirect; system check `stapel_billing.W102` says so on every boot. |
| `ENTITLEMENT_KEYS` | `[]` | Feature keys this deployment recognises, on top of the ones the shipped plan ladder declares. A key outside the vocabulary is denied by `billing.check_entitlement` (`reason="unknown_key"`), and a configured plan that mentions one fails the boot check `stapel_billing.E101`. |
| `ALLOW_UNKNOWN_ENTITLEMENT_KEYS` | `False` | Escape hatch: let an unrecognised entitlement key be allowed again (and silence `E101`). System check `stapel_billing.W101` names it on every boot, the way `W102` names the redirect hatch. |
| `ALLOW_UNKNOWN_PLAN_SLUGS` | `False` | Escape hatch: let a plan slug that is **not** in `PLANS` (a renamed/retired plan still on a live subscription, or a default plan outside the host's ladder) be treated as "no ceilings" again instead of `reason="unknown_plan"` (and silence `E102`). |
| `ALLOW_UNCONFIGURED_PAYMENT_PROVIDER` | `False` | Escape hatch for a developer's machine: let an unconfigured provider answer with dev placeholders (fake checkout session, portal link to nowhere, cancel that cancels nothing) instead of refusing. Silences `E104`, reported by `W104`. |
| `HOLD_DEFAULT_TTL_SECONDS` | `3600` | How long a `services.hold()` reservation stays valid when the caller sets no deadline of its own — the bound on how long a crashed pipeline can keep a customer's credits reserved. `expire_holds` releases holds past it. `0` (or `None`) means "never sweep", which is a decision, not a default. |
| `STRIPE_LOOKUP_USES_SDK_HTTP_CLIENT` | `False` | Send the refund webhook's invoice-payment lookup through the SDK's `stripe.default_http_client` (and its timeout) instead of the lookup's own 8-second session. The subscription calls of an account closure or erasure follow the same switch, never with a retry. |
| `STRIPE_WEBHOOK_HANDLERS` | `{}` | Stripe event type → handler, merged **over** `webhooks.BUILTIN_STRIPE_HANDLERS` (last-wins per type — same canon as `STAPEL_NOTIFICATIONS["TYPES"]`). A value is a callable taking the event dict, a dotted path to one, or `None` to switch a built-in off. This is how a host adds an event type the library does not carry, or replaces what `checkout.session.completed` does — without forking the view. An entry that does not import is boot check `stapel_billing.E106`. |
| `PLAN_BUNDLE_ENTITLEMENTS` | `"stapel_billing.services.default_plan_bundle_entitlements"` | Who receives a plan bundle no payment provider grants. In `import_strings` and `no_env` (it decides who is handed free credits). A zero-argument callable yielding `{"user_id": ..., "plan": <slug>}` mappings — optionally `wallet_id` / `credits` / `period_key` / `expires_at` — or `(user_id, plan_slug)` pairs. Plan membership is HOST knowledge; the default reads the local `Subscription` row and skips Stripe-billed ones. |
| `LEGACY_IDEMPOTENCY_JSON_LOOKUP` | `True` | Keep answering the pre-0.11.0 spelling of the retry key (`metadata->>'idempotency_key'`) after the indexed `Transaction.idempotency_key` column misses. Expand-only: rows written before 0.11.0 carry the key only in `metadata`, so turning this off before backfilling the column makes every old key a fresh charge. |
| `STRICT_CHECKOUT_RECONCILIATION` | `True` | Reconcile the provider's checkout session (mode, payment status, currency, amount vs. the catalog price, buyer) before granting credits or a plan. Off means the session's metadata is taken on faith. |
| `CANCEL_SURVEY*` (six keys) | off | The cancellation survey — see "Cancellation survey". |

### Payment providers (dotted-path swap)

Implement the ABC `stapel_billing.providers.base.PaymentProvider` and point the setting
at it — no fork:

```python
# myproject/billing.py
from stapel_billing import PaymentProvider

class AcmeProvider(PaymentProvider):
    name = "acme"
    ...

# settings.py
STAPEL_BILLING = {"PAYMENT_PROVIDER": "myproject.billing.AcmeProvider"}
```

ABC contract (the first four are abstract and must be implemented):

| Method | Signature | Contract |
|---|---|---|
| `create_checkout_session` | `(*, user, package, plan, success_url, cancel_url) -> (checkout_url, session_id)` | Start checkout for a one-off *package* or recurring *plan*. |
| `create_portal_session` | `(*, customer_id, return_url) -> str` | Self-service billing portal URL. |
| `cancel_subscription` | `(subscription_id) -> None` | Cancel at period end. No-op when unconfigured; **must raise** on failed remote call (callers refuse to mark cancelled locally otherwise). |
| `verify_webhook` | `(payload: bytes, signature: str) -> dict` | Parse + verify an incoming webhook; raises `ValueError` on bad signature / unconfigured provider. |
| `bounded_calls` | `() -> context manager` | Optional; the default bounds nothing. The subscription calls of a closure or an erasure run inside it, because core may hold a transaction open around them: a call in it should end within seconds and not be retried. |
| `expire_checkout_session` | `(session_id) -> str` | Optional; default `NotImplementedError` (see Plan checkout). |
| `checkout_session_state` | `(session_id) -> "open" \| "complete" \| "expired" \| "missing"` | Optional; default `NotImplementedError`. Reads and changes nothing; no answer raises. |
| `customer_exists` | `(customer_id) -> bool` | Optional; default `NotImplementedError`. Can the customer be read with this key, a deleted one included. False only when the provider says it has none; no answer raises. Without it, an erasure whose subscription the provider does not know waits for an operator. |
| `cancel_subscription_now` | `(subscription_id) -> None` | Optional; default `NotImplementedError`. End it immediately. Returning means the provider confirmed it is ended, was already ended or does not exist; a rejected or unauthorised key raises; safe to repeat. Without it an erasure of a subscribed account waits (see Erasure). |
| `resume_subscription` | `(subscription_id) -> None` | Optional; default `NotImplementedError`. Undo `cancel_subscription` before the period ends; safe to repeat. |

Providers must read credentials lazily (at call time, via `billing_settings`), never at
import — see `StripeProvider.api_key` / `.webhook_secret` properties for the pattern.

### Swappable models

None. This module defines no swappable models of its own; it binds to the host user
model via `settings.AUTH_USER_MODEL` (standard Django swap — that is the only model
seam). `Wallet`, `CreditLot`, `CreditHold`, `HoldAllocation`, `Transaction`, `Subscription`,
`StripeWebhookEvent`, `ProviderGrant`, `Payment`, `PaymentItem`, `PaymentItemFacet`, `PaymentStatusChange`, `PaymentRefund`, `PaymentProviderEvent`, `MockProviderObject` have fixed `db_table` names (`billing_*`). Extend user-visible billing data in an app-layer model
with a FK/OneToOne to the user or to these tables — do not fork to add fields.

### Serializer seams (`views.py`)

Every billing view mixes in `SerializerSeamMixin` with class attributes
`request_serializer_class` / `response_serializer_class` and overridable getters
`get_request_serializer_class()` / `get_response_serializer_class()`. To change a
request/response payload shape: subclass the view, set the class attribute (or override
the getter for per-request decisions), and mount your subclass in the host project's
URLconf instead of the stock route — HTTP method bodies stay untouched.

| View | Route (name) | Request serializer | Response serializer |
|---|---|---|---|
| `WalletView` | `wallet` | `WalletUpdateRequestSerializer` | `WalletResponseSerializer` |
| `TransactionListView` | `wallet-transactions` | — | `TransactionListResponseSerializer` |
| `CatalogView` | `catalog` | — | `CatalogResponseSerializer` |
| `CheckoutView` | `checkout` | `CheckoutRequestSerializer` | `CheckoutResponseSerializer` |
| `CustomerPortalView` | `customer-portal` | — | `CustomerPortalResponseSerializer` |
| `SubscriptionView` | `subscription` | — | `SubscriptionResponseSerializer` |
| `SubscriptionCancelView` | `subscription-cancel` | `SubscriptionCancelRequestSerializer` (read while `CANCEL_SURVEY` is on) | `SubscriptionResponseSerializer` |
| `StripeWebhookView` | `stripe-webhook` | — | — |
| `InternalDebitView` | `internal-debit` | `CreditDebitRequestSerializer` | `CreditOperationResponseSerializer` |

### Events & functions (comm surface)

Transport-agnostic via `stapel_core.comm` (in-process in a monolith, bus consumer in
microservices — same code). Emits go through the transactional outbox inside the
webhook's atomic block: an event leaves iff the DB transaction commits. JSON Schemas
live in `schemas/emits/`, `schemas/consumes/` and `schemas/functions/`.

**Emits** (from `services.py`, keyed by `user_id`):

| Event | Payload (required) | When |
|---|---|---|
| `payment.completed` | `user_id`, `amount_cents`, `currency`, `transaction_id`, `created_at` (+ optional `package` / `plan`, `invoice_id`, `billing_reason`, `attempt_count`, `period_start` / `period_end`, `invoice_url`, `simulated`) | Package purchase, a plan's first payment, every paid plan invoice (a plan without credits included) |
| `payment.refunded` (credit and plan payments) | `user_id`, `refund_amount_minor` (this refund), `currency`, `created_at`, `refund_id`, `refund_kind`, `provider`, `simulated` | `charge.refunded` (once per provider refund), a dispute closed lost |
| `payment.completed` / `payment.failed` / `payment.needs_review` / `payment.refunded` (reference payments, since 0.26.0), `payment.refund_failed` (since 0.26.1) | `payment_id`, `items`, … — see **Reference payments** | Provider-measured transitions of a reference payment |
| `subscription.changed` | `user_id`, `plan`, `status` (+ `current_period_end`) | Subscription created / status updated / deleted |
| `subscription.duplicate_detected` (Unreleased) | `user_id`, `loser_subscription_id`, `rule`, `detected_at` (+ `kept_subscription_id`, `kept_plan`, `loser_plan`, `session_id` or `invoice_id`) | Once per duplicate subscription recorded (see **Duplicate subscriptions**); the bundled subscriber sends `billing.duplicate_subscription` when it carries `session_id` (found at a paid checkout), never for one found at a renewal |
| `subscription.cancellation_surveyed` (Unreleased; from `cancellation.py`) | `survey_id`, `user_id`, `plan`, `reason`, `has_comment`, `cancelled_at` | Once per stored cancellation survey; never the comment text (see **Cancellation survey**) |
| `gdpr.section.erased` | `owner`, `subject_type`, `subject_key`, `correlation_id`, `receipt_id`, `counts` | Receipt for one erasure — same transaction as the erasure (see **Erasure**) |
| `gdpr.owner.alive` | `owner`, `subject_types` (+ `correlation_id`) | Answer to the liveness probe |

**Consumes** (`actions.py`, `@on_action`, plus the three the erasure
registration subscribes; handlers must be idempotent — delivery is
at-least-once). The erasure protocol is not written here: `apps.ready()`
calls `stapel_core.gdpr.register_gdpr_owner("billing", SUBJECT_TYPES,
erase_subject)` and core supplies the three handlers, with the deterministic
receipt id and the receipt inside the erase's transaction. Registering by
name is also what stands core's provider bridge down for this section
exactly rather than for the whole app (`gdpr.W012`):

| Event | Handler | Effect |
|---|---|---|
| `gdpr.erasure.requested` | core, via `register_gdpr_owner` | Erase this owner's slice of the subject, receipt `gdpr.section.erased` with counts |
| `gdpr.owner.probe` | core, via `register_gdpr_owner` | Answer `gdpr.owner.alive` — from the same module as the erasure, which is what makes it evidence |
| `user.deleted` | core, via `register_gdpr_owner` | DEPRECATED account signal, routed through the same `erase_subject("account", …)` |
| `user.merged` | `handle_user_merged` | The other half of an account's life cycle (stapel-auth 0.30.0), routed through `services.merge_wallets`. **Merge policy: the credits MOVE and the ledger says so** — the merged wallet's lots move (never a summed integer: a lot carries its own expiry, and adding two balances would turn an expiring bundle into non-expiring cash), transactions/holds/debts follow, ONE explicit `ADJUSTMENT` row on the survivor explains the balance change, and the merged wallet is closed at zero with a `merged_into` stamp. **Exactly once**: the row carries a deterministic key derived from the pair of ids (`services.merge_idempotency_key`), so a redelivery credits nothing. Answering only `user.deleted` is `stapel_core.lifecycle.E001` |
| `user.deletion_initiated` | `handle_deletion_initiated` | The closing account's provider subscription is stopped as `CLOSURE_SUBSCRIPTION_CANCEL` says (default: it does not renew). Raises until the provider confirmed, so the event is delivered again |
| `user.deletion_cancelled` | `handle_deletion_cancelled` | A renewal the closure turned off is turned on again; one the customer had turned off stays off |

**Functions provided** (`entitlements.py`, registered in `apps.ready()`; payload
contracts in `schemas/functions/`):

| Function | Payload | Returns |
|---|---|---|
| `billing.check_entitlement` | `user_id`, `key` (+ `quantity`=1 — the prospective total; billing tracks no usage) | `{allowed, limit, reason}` — checks `key` against the effective plan's `PlanCatalogEntry.entitlements`. `bool` value = feature switch, `int` = ceiling (`quantity <= value`), key absent from *this plan* but part of the deployment's vocabulary = **allowed, no limit** (how the upper plans say "unlimited"), key outside the vocabulary = **denied** with `reason="unknown_key"` (see `ENTITLEMENT_KEYS`). No/cancelled/incomplete subscription resolves to the default plan (`free`). |
| `billing.debit` | `user_id`, `credits`, `idempotency_key` (required — comm is at-least-once; + optional `type`/`description`/`metadata`/`allow_partial`) | `{ok, balance, reason, transaction_id?}` — wrapper over `services.debit` with its idempotency contract; failures are structural (`ok=false` + `insufficient_credits` / `user_not_found`), never exceptions. With `allow_partial=true` the wallet is charged what it has and the answer also carries `requested` / `debited` / `shortfall` / `debt_id`. |
| `billing.credit` | `user_id`, `credits`, `idempotency_key` (required, unique per wallet across all ledger rows), `source` (required: `grant` / `adjustment`; + optional `type` (`adjustment` default / `subscription_bonus`) / `description` / `metadata` / `expires_at` / `identity`) | `{ok, balance, reason, transaction_id?}` — service-to-service grant over `services.credit` (no user-facing route; a peer rewarding a user, e.g. a referral bonus). A replay answers with the first transaction and the balance it left, and credits nothing — concurrent duplicates serialise on the wallet row lock. `reason` is `user_unknown` / `user_inactive` / `invalid_expires_at` (unparseable or not in the future) / `idempotency_conflict` (the key names a different amount/source or a debit; nothing moved). |
| `billing.can_afford` | `user_id`, `credits` | `{ok, affordable, balance, shortfall, reason}` — a pure read: no lock, no hold, no lot. `ok=false` means the question was unanswerable (`user_not_found`); `ok=true, affordable=false` is the real answer "no" (`insufficient_credits`). Nothing is reserved, so two callers can both be told yes. |
| `billing.hold` | `user_id`, `credits`, `idempotency_key` (required, unique per wallet; + optional `type`/`description`/`metadata`/`expires_in_seconds`) | `{ok, hold_id, balance, reason}` — reserves the credits out of the lots; `reason` is `insufficient_credits` / `user_not_found` / `hold_already_resolved` (the key names a hold that is **captured** — the answer carries that hold's `hold_id` and `status`, and **nothing is reserved**; a released or expired hold is re-armed instead and answers `ok=true` with the same `hold_id`). |
| `billing.capture` | `hold_id` (+ optional `actual_credits`/`description`/`metadata`) | `{ok, balance, transaction_id, reason}` — bills the hold and writes the ledger row; `reason` is `hold_not_found` / `hold_not_held` / `insufficient_credits` (the last leaves the hold *held*, so the caller may capture at the reserved amount instead). |
| `billing.release` | `hold_id` | `{ok, balance, status, reason}` — gives the credits back with their original expiry; a hold that is already resolved is a no-op. `reason` is `hold_not_found`. |
| `billing.get_cancellation_survey` (`cancellation.py`) | `survey_id` | `{ok, survey, reason}` — a pure read of one survey: `survey` = `{survey_id, user_id, plan, reason, comment, cancelled_at}`; `reason` is `survey_not_found`, also after an erasure. |

Callers that must degrade when billing is absent catch `FunctionNotRegistered` /
`FunctionRouteNotConfigured` and treat it as "allowed" (see stapel-workspaces).
The HTTP endpoint `internal/debit` remains for deployments routing over HTTP (pass
`idempotency_key` — duplicates short-circuit to the original transaction).

## Erasure

This module is a GDPR **data owner**. Its name is `billing` — the string on
`BillingGDPRProvider.section`, and the one a host must use in
`STAPEL_GDPR["DATA_OWNERS"]`, because an owner with two names is an owner whose
receipts land on nobody's part.

**Erasure removes the person; the bill stays.** A wallet's history is the product's
financial record — what was purchased, what was spent, what expired — so nothing here is
deleted. `stapel_billing.gdpr.erase_subject("account", user_id)` is the one operation,
reached identically by the in-process provider (monolith) and by the
`gdpr.erasure.requested` subscriber (fleet):

| What | Erasure does |
|---|---|
| `Wallet.user`, `Subscription.user` | detached (`NULL`); `user_pseudonym` = `erased:<hmac>` — a keyed HMAC-SHA256 under `SECRET_KEY`, the `stapel_video.presence.pseudonymize_user` funnel, truncated to 32 hex |
| `Transaction.description`, `CreditHold.description` | blanked — the argument is free-form, and a host that files a meeting title there has filed content |
| `Transaction.metadata`, `CreditHold.metadata` | cut to `LEDGER_METADATA_KEYS` (`package`, `plan`, `lot_id`, `lots`, `hold_id`, `source`, `expires_at`). Allowlist, not denylist: a key nobody anticipated falls on the erasing side |
| `Subscription.stripe_customer_id` / `stripe_subscription_id`, and the `StripeWebhookEvent.payload` rows keyed on them | cleared / replaced with `{"erased": true}` — a Stripe payload carries the person's email, address and card details. The webhook **row** stays: its `stripe_event_id` is the unique key that stops a redelivery from crediting a wallet twice |
| `ProviderGrant` rows of scopes `plan_checkout` (`external_id` = the user id), `plan_checkout_session` and `package_checkout_session` (`"<user id>:<session id>"`) | deleted, the sessions once they are expired at the provider — a checkout's bookkeeping, keyed by the user id. Not counted in the receipt. Other `ProviderGrant` rows (claims keyed by provider ids, the duplicate-subscription review rows keyed by a subscription id) stay: they stop a second grant or drive the cancel of a subscription that still charges |
| the user id and the provider ids the erasure knew (customer, subscription, and the invoices, payments and charges of their ledger rows and stored events) | their keyed digests are kept as `ProviderGrant` rows of scopes `erased_user` and `erased_object`, so that a later event can be recognised (below) |
| `PendingSubscriptionPeriod` rows of the customer | deleted |
| `CancellationSurvey` rows | deleted, counted as `cancellation_surveys` — the person's own words, not a financial record. The export lists them |
| amounts, credit counts, `balance_after`, lot expiries, timestamps | untouched — an erasure that restated a closed reporting period would be a bookkeeping change wearing a privacy costume |

`CreditLot` and `HoldAllocation` are deliberately absent: they carry no free text and no
id of their own, so the wallet's pseudonymization *is* their erasure, and counting them
would inflate a receipt with work that was not done.

**Subject types: `account` only.** Every row in this package hangs off a `Wallet` or a
`Subscription` keyed by exactly one id — the user's. There is no `workspace_id` column
and no `billing.*` payload that carries an entity id, so a `workspace` or `meeting`
erasure has no key to match on here; claiming the type would produce a receipt for work
nobody could have done. The probe answers what this module can really erase, not what a
settings file hoped for.

**The receipt.** `gdpr.section.erased` carries `counts = {wallets, subscriptions,
transactions, credit_holds, webhook_events}` — rows *touched* — and is emitted inside the
same transaction as the erasure, so a rollback takes the receipt with it. Redelivery is
expected (at-least-once): the second run finds a detached wallet, touches nothing, and
receipts zeroes under the same deterministic `receipt_id`.

**Schema note (0.9.0).** `Wallet.user` / `Subscription.user` became nullable and moved
from `CASCADE` to `SET_NULL` (migration `0004`). Both changes were preconditions, not
polish: the 0.8.x provider ran `update(user_id=None)` against a NOT NULL column inside a
bare `except Exception: pass`, so it raised on every wallet and reported success; and a
`CASCADE` from the auth user row hit `Transaction.wallet`'s `PROTECT` and raised
`ProtectedError`, failing the account deletion on the very rows it was meant to preserve.

### The subscription of a closing or erased account (`account_closure.py`)

| When | What happens at the provider |
|---|---|
| `user.deletion_initiated` | `CLOSURE_SUBSCRIPTION_CANCEL`: `period_end` (default) or `immediate` |
| `user.deletion_cancelled` | the renewal is turned on again, if the closure turned it off and the subscription has not ended |
| erasure (`erase_subject`) | `ERASURE_SUBSCRIPTION_CANCEL`: `immediate` (default) or `period_end`, and the open checkout sessions are expired, **before** the provider ids are blanked |

- **An erasure waits for the provider.** Until the cancel is confirmed,
  `erase_subject` raises `account_closure.SubscriptionCancelPending` before it
  writes anything: no receipt leaves, the event is delivered again, and
  stapel-gdpr shows the `billing` part as open (`manage.py
  gdpr_stuck_erasures`, `gdpr.erasure.timeout`). An ERROR line names the
  row it waits for. A refusal, a timeout, an unreadable provider and an
  adapter without `cancel_subscription_now` all wait.
- **A repeat has no second effect.** Each attempt reads the subscription
  first. One that has ended, or that the provider does not know, needs no
  cancel; so does a retry after a cancel whose answer was lost.
- **"Does not know" is the provider's own answer.** For Stripe that is a 404
  with the code `resource_missing`. A rejected key (401), a key without
  access (403), a 404 without the code and "a similar object exists in the
  other mode" are not measurements: the erasure, the closure and the resume
  wait. A valid key of another account gets `resource_missing` too, so the
  customer is read with the same key (`customer_exists`; a deleted customer
  is still readable). Only an account that knows the customer is believed.
- **The operator's release.** When the provider knows neither, the step waits
  until a person has checked the key and runs `manage.py
  billing_release_erasure <row> --actor <user id> --reason "<why>"`. The
  command only reads the provider. It prints the row, the state of its owner,
  what the provider says and what it is about to do, without provider ids, and
  releases nothing but that double denial or a row the adapter cannot read and
  settle. An open checkout session is never released; `--expire` expires it at
  the provider. A row of an account without a waiting erasure or closure is
  refused before the provider is asked, with `--expire` too: a mistyped key
  must not reach a customer. The account is known to be waiting from
  `ProviderGrant` rows of scopes `erasure_waiting` and `closure_open` (digests,
  written when the event arrives, deleted by the erasure or the reopening).
  Every action writes an `ErasureRelease` row (row key, digest of the object,
  action, actor, reason, time), which stays as the audit record and covers
  that object only.
- **What an adapter does not implement is never a success.** Without
  `expire_checkout_session` the session is read (`checkout_session_state`) and
  must have expired; without both, or without `cancel_subscription_now` or
  `resume_subscription` where a subscription cannot be read either, the step
  waits for the operator. Without `fetch_subscription` a period-end cancel is
  sent on every attempt, whatever the local row says. A readable subscription
  passes as soon as the provider says so, for example after a person ended or
  resumed it there.
- **Open checkouts are expired** after the subscription is stopped and before
  anything is erased. The sessions are on record (`plan_checkout_session`,
  `package_checkout_session`). No answer, or a session that is paid or being
  paid, holds the erasure; the session's own event then records the
  subscription, and the retry ends it. A failed step does not keep the other
  from being tried. A session past its lifetime is asked about too: it may have
  been paid and its event lost. One whose payment is applied (a
  `checkout_session` claim) does not hold.
- **Every subscription known to be the account's is ended**
  (`account_links.py`): its row; the subscriptions its stored events, parked
  periods and ledger rows name; recorded duplicates; the row of an account
  merged into it, and a row whose user was deleted first. What the user id no
  longer finds is linked by `ProviderGrant` rows of scopes `account_row`,
  `account_merged` and `account_subscription` under a digest of the user id,
  written at the merge, before the user is deleted (`pre_delete`), with a
  duplicate, and when the erasure is requested. One that another user's row
  names, or that a stored event says has ended, is not asked about. A duplicate
  that nothing here attributes is read at the provider; another account's is
  left alone, one that names nobody gets its cancel at the period end.
- **Whose cancel it was** is decided by records, never by times. The intent
  (`closure_renewal_intent`) is committed before the provider is asked; the
  answer turns that row into `closure_renewal_off`, or writes nothing if an
  erasure has deleted it. Both, and the moment a closure was cancelled
  (`closure_cancelled`), are committed in a transaction of their own on a second
  connection, so a rollback of the relay's batch keeps them and another worker
  sees them at once. Confirmed: a cancelled closure turns the renewal on again.
  An intent (the answer was lost, or is not there yet while the renewal is
  already off): an ERROR line for a person, nothing is resumed. No row: the
  customer's own, left alone; a cancel through `POST subscription/cancel`
  deletes the row. The row belongs to the closure that wrote it; one
  left by an earlier closure resumes nothing, and a cancellation stamped before
  the closure on record gets the ERROR line. If the intent cannot be written,
  the provider is not asked: a pool of one connection keeps the closure
  pending. SQLite has one writer: the records share the caller's
  transaction there, and a renewal found off without one gets the ERROR line.
- **Logs.** A step that waits logs the row, the kind of failure and the HTTP
  status; the provider's message and the traceback may hold ids and are left
  out. The Stripe adapter drops what the SDK and the HTTP client under it log
  during its calls (`_HTTP_LOGGERS`: `stripe`, three of `urllib3`, `httpx`, two
  of `httpcore`). `STRIPE_LOG` and
  `stripe.log` print to stderr past them: leave both unset.
- **The calls are short.** Core runs an erasure inside a database
  transaction, and its outbox relay runs handlers while it holds the rows of
  the batch. This module locks no row of its own before the provider has
  answered, and the Stripe adapter makes one attempt per call with a deadline
  of 8 seconds (`bounded_calls`), where the SDK alone would wait 80 seconds
  three times. The redelivery of the event is the retry. Known limits: name
  resolution (DNS) is not bounded, and the relay holds up to 100 outbox rows
  for that time.
- **No provider subscription id, no provider call.** Such a row is detached
  as before, and a NULL id stays NULL.
- An erased row whose cancel was confirmed reads `status = "cancelled"` (with
  `period_end`: `cancel_at_period_end = True`).
- The records behind it are `ProviderGrant` rows of scopes
  `closure_renewal_intent` and `closure_renewal_off`
  (`"<subscription>:<start of the closure, unix ms>"`) and `closure_cancelled` (`"<user id>:<unix ms>"`);
  the erasure deletes them.

### Events after an erasure (`erased_subjects.py`)

The provider keeps sending events about an erased customer. The webhook view
decides before it stores anything:

| The event | What happens |
|---|---|
| holds an id whose digest an erasure left, anywhere in its object, or names an erased user (`metadata.user_id`, `client_reference_id`) | dropped |
| names a user this service does not have (`metadata.user_id`), and no subscription or payment of an existing user is behind it | dropped |
| anything else, in particular an event that names an existing user, or no user at all | stored and handled as before |

- Dropped means HTTP 200 with `{"status": "dropped"}`, no
  `StripeWebhookEvent` row, no parked period, no handler call (a host's
  handler included), one count of `billing_webhook_events_dropped_total`
  (`why` = `erased` or `unknown`) and one log line that names nobody (WARNING
  for `unknown`). An event that says the provider still charges adds an ERROR
  line with the event's id, by which it is found at the provider.
- It applies to every event type, handled or not.
- A new customer's `customer.subscription.created` may still precede the
  checkout: it names an existing user, or nobody, and its period is parked.
- An erasure and the webhooks of the same account exclude each other
  (`account_links.lock_accounts`, an advisory lock per account on PostgreSQL;
  SQLite has one writer; on MySQL there is no account lock and they can run
  beside each other): the handler either has committed and is erased, or
  waits and then finds the digests before it writes. An event row stored
  meanwhile is removed by the view's second look or the erasure's sweep.
  A row that was already stored keeps its event id with an erased payload.
- The digests are HMAC-SHA256 under a random salt stored in the database
  (`ErasureSalt`, one row), so rotating `SECRET_KEY` loses none. The first
  erasure (or release) creates it; until then there is nothing to recognise.
  If the row is gone while digests exist, `ErasureSaltMissing` is raised: no
  webhook is stored (HTTP 500, the provider sends it again) and no erasure is
  answered until the row is restored from a backup. It is never replaced. A
  backup restored whole brings salt and digests of the same moment; erasures
  made after it must be requested again, as their data is back too.

`manage.py billing_audit_closed_accounts` reads local rows only and writes
nothing. For subscriptions without an owner or with an inactive one it counts:
`looks live` (a provider id, and nothing says it stopped), `cannot be judged`
(the id is blank: check at the provider), `renewal off`, `ended` and `no
provider subscription recorded`. It lists the row keys of the first two. An
inactive owner may be a suspended account rather than a closed one.

### Django signals

Sent via `stapel_core.signals` (in-process, host apps connect receivers freely):

| Signal | Sender | Kwargs | When |
|---|---|---|---|
| `payment_completed` | `Transaction` | `user`, `credits`, `transaction` | Alongside every `payment.completed` emit |
| `subscription_changed` | `Subscription` | `subscription` | Alongside every `subscription.changed` emit |

### Stripe webhook routing (registry seam)

`StripeWebhookView` dispatches through `stapel_billing.webhooks`, not an if/elif chain: the effective map is `STAPEL_BILLING["STRIPE_WEBHOOK_HANDLERS"]` merged over `BUILTIN_STRIPE_HANDLERS` (last-wins per event type). A value is a callable taking the raw event dict, a dotted path to one, or `None` to disable a built-in; readers are `get_stripe_handler(event_type)`, `stripe_handlers()` and `registered_stripe_events()`. Built-ins are dotted paths resolved at dispatch, so replacing `services.handle_*` actually replaces what runs. An event type with no handler is acknowledged and logged, exactly as before.

What the registry does **not** own is the point: signature verification, the idempotency claim, the row lock and the `processed_at` mark stay in the view and wrap every handler, so an override cannot opt out of the guarantees that keep one paid checkout from being credited twice.

### Webhook idempotency (contract, not a seam)

`StripeWebhookView` verifies the signature via the configured provider, then claims the
event: `StripeWebhookEvent.get_or_create(stripe_event_id=...)` → already-processed
events (with `processed_at` set) return `{"status": "duplicate"}`; a row **without**
`processed_at` is a previous failed attempt and is reprocessed on the provider's retry.
The handler runs under `select_for_update()` on the event row, and the `processed_at`
mark commits atomically with the handler's effects (credit grants, emits). That claim covers one *event*; the business object an
event describes is claimed separately by `services.claim_provider_object()` under the
`ProviderGrant` unique constraint, because Stripe describes one paid invoice (or one
completed session) in several distinct events that can be delivered concurrently.
Checkout grants are additionally reconciled against the catalog entry the session's
metadata names — mode, payment status, currency, amount (net of coupon) and buyer —
before any credit is written (`STRICT_CHECKOUT_RECONCILIATION`). The refund handlers
claim per **event** (scope `clawback`), because two partial refunds of one charge are
two real clawbacks; their `payment.refunded` is claimed per cumulative refunded total
of the charge (scope `refund_fact`).

**Ordering is not promised** (0.11.0). `customer.subscription.*` can land before the
checkout that creates the local row, and that payload is the only one carrying the
billing period. The handler used to return silently, so the checkout granted an
*undated* subscription lot and the event that would have dated it was already marked
processed — the bundle a cancelled subscriber kept never expired. Now the period is
parked in `PendingSubscriptionPeriod` under the provider's subscription id, and the
checkout claims it before it reads `current_period_end`. `handle_subscription_deleted`
also stamps the period, since a cancellation is the last event that carries one.

### Admin categories (`stapel_core.access`, admin-suite AS-5)

`StripeWebhookEvent` and `ProviderGrant` are decorated `@access.ops` (read-only journal — add/change/delete
forbidden for everyone including superuser at the admin layer; view requires HIGH
clearance) and its `ModelAdmin` subclasses `stapel_core.django.admin.base.
StapelModelAdmin`. It is an idempotency/delivery log for inbound Stripe webhooks
(`stripe_event_id`, `payload`, `processed_at`) that staff never edit — mutation only
happens through the webhook claim protocol above. `Wallet`, `CreditLot`, `CreditHold`, `HoldAllocation`, `Transaction`, and
`Subscription` are business tables and stay undecorated (implicit `@access.standard`);
their `ModelAdmin`s make the lot/hold fields read-only, because moving credits outside
`services.py` skips the lock and the ledger row that explains the move.
No model in this repo stores a secret/token/credential value — `STRIPE_SECRET_KEY` /
`STRIPE_WEBHOOK_SECRET` are process settings read lazily via `billing_settings`, never
persisted to a DB field — so `@access.secret` does not apply anywhere here. The same holds for
reference-payment merchant secrets (`MERCHANT_RESOLVER`, per call). `PaymentProviderEvent` and
`MockProviderObject` are `@access.ops`, and so is `CancellationSurvey` (the comment is personal data); the payment tables are read-only in the admin.

### Error localization

`docs/errors.json` is the existing en canon (the `generate_error_keys` codegen
artifact — the array of `{code, status, params, remediation, en}` the frontend
error bundle is generated from). **Error localization** (i18n-shipping.md §5):
ru ships as a flat `translations/errors.ru.json` catalog with a
`translations/.state.json` provenance sidecar, and human-readable references
[Errors (EN)](docs/errors.en.md) · [Ошибки (RU)](docs/errors.ru.md). Semantics
of the i18n seams (library-standard §3.3 — MODULE.md states the merge
semantics of each key): the **error registry** is `dict.update`/**last-wins**
(a host `errors.py` autodiscovered after ours overrides an en text — and its
raise-time render — without a fork); the **locale catalogs** are discovered
over INSTALLED_APPS and merged **later-wins** (a host app's
`translations/errors.<lang>.json` overrides our texts, and an override MUST
keep the canon's `{param}` slots — gated). ru provenance is honest: 50 keys
seeded from the curated `stapel-translate` builtin fixtures (`origin:
seed:stapel-builtin`, no tokens spent), 3 billing-only keys
machine-translated (`origin: llm`, unreviewed — the gate's W-counter, cleared
by `translate_catalogs --approve`). Gate + regenerate: `tests/test_error_i18n.py`
(`check_translation_catalogs` — E on missing/stale/params/byte-instability);
regenerate with `STAPEL_REGEN_ERROR_I18N=1 pytest
tests/test_error_i18n.py::test_regen` and commit `translations/errors.ru.json`,
`translations/.state.json`, `docs/errors.{en,ru}.md`.

### Contract emission — the `schema` + `flows` + `errors` triad

This module emits its **own** machine-readable API contract, per-module, so the
frontend codegen reads a committed, version-pinned artifact instead of checking
out the monolith aggregate at floating `main` (contract-pipeline.md §2, verdict
**A**: contract = a reviewable commit, like `docs/errors.json` always was; copied
from stapel-auth's reference implementation, contract-pipeline.md §7 Wave 1). The
triad lives in `docs/`:

```
docs/schema.json   drf-spectacular OpenAPI, this module only, canonical /billing/api/ prefix
docs/flows.json    generate_flow_docs machine artifact — [] (no @flow_step in this module)
docs/errors.json   generate_error_keys registry (unchanged by this — already the etalon)
```

The emitted `schema.json` is **byte-identical to the monolith aggregate's billing
slice** — the 9 paths under `/billing/api/` plus the transitive `$ref` component
closure (14 components) they reference.
`tests/test_contract.py::test_matches_monolith_billing_slice` asserts it in the
workspace (skipped in module CI, where the monolith isn't checked out).

**Harness** (`_codegen_settings.py` / `codegen_urls.py` / `_codegen.py`, copied
from stapel-auth): `codegen_urls.py` mounts only `stapel_billing.urls` — unlike
auth+gdpr, billing has no sibling co-mounted under the same monolith prefix.
`_codegen.py` pins `spectacular_settings.SCHEMA_PATH_PREFIX = "/"` (same
multi-module-common-prefix reproduction as auth) and, **billing-specific**, also
calls `stapel_core.django.openapi.swagger._register_jwt_auth_extension()`
directly. That registration is normally a side effect of some *other* module's
`urls.py` calling `get_swagger_urls()` (auth+gdpr both do) — process-global, so
it silently applies to every operation drf-spectacular sees in the same schema
pass, including billing's, in the monolith. Billing has no such sibling to
co-mount (one under `billing/api/` would incorrectly add its paths to this
module's own schema), so the harness reproduces the side effect directly instead
of borrowing a sibling's endpoints. Without it, drf-spectacular logs "could not
resolve authenticator" and every operation is missing its `security` /
`JWTCookieAuth` block relative to the monolith slice.

**Gate:** `make contract` re-emits; `make contract-check` regenerates into a temp
dir and diffs. Regenerate after any serializer/view/url/error change:

    make contract        # or: python -m stapel_billing._codegen --out docs

then commit `docs/{schema,flows,errors}.json`.

## Anti-patterns

- **Don't fork to add a payment provider.** Subclass `PaymentProvider` in the app layer
  and point `STAPEL_BILLING["PAYMENT_PROVIDER"]` at the dotted path.
- **Don't bypass webhook idempotency.** Never call `services.handle_*` from a custom
  endpoint without the `StripeWebhookEvent` claim + `select_for_update` protocol, and
  never accept webhook payloads without `verify_webhook`. At-least-once delivery will
  double-grant credits otherwise.
- **Don't guard a grant by reading the ledger.** "Has this invoice been credited?"
  answered with a `filter(...).exists()` over `Transaction.metadata` is a
  read-then-write: two deliveries that both read before either writes both pay out.
  Claim the object with `services.claim_provider_object()` inside the granting
  transaction and let the unique constraint pick the winner.
- **Don't grant on provider metadata alone.** Metadata says what we asked for; the
  session's `mode`, `payment_status`, `currency` and `amount_total` say what actually
  happened. Reconcile them against the catalog entry before crediting — an unpaid or
  underpaid session completes too.
- **Don't import other `stapel-*` modules.** Cross-module effects go through comm
  events (`payment.completed`, `subscription.changed`), core signals, or HTTP. This
  module imports only `stapel_core`.
- **Don't touch `Wallet.balance`, `CreditLot.credits_remaining` or create `Transaction`
  rows directly.** Use `credit()` / `debit()` / `hold()` / `capture()` / `release()` —
  they take the wallet row lock, walk the lots in the one sanctioned order and
  recompute the balance cache from what they actually moved. A hand-set balance is a
  wallet with nothing in it to spend, and `reconcile_wallets` will name it.
- **Don't compute `available = balance - sum(open holds)`.** `balance` is already
  spendable-now: `hold()` really removes the credits. Recomputing an overlay is a
  read-then-write two concurrent requests both win.
- **Don't debit an estimate and refund the difference later.** Use `hold()` +
  `capture(actual_credits=...)`; a refund that never runs because the worker died is a
  charge for work nobody did.
- **Don't credit released credits back with `credit()`.** `release()` restores them
  per-lot with the original expiry; a plain `credit()` would turn an expiring
  subscription bundle into credits the deployment can never reclaim.
- **Money stays in minor units.** `price_cents` / `amount_cents` are integers; wallet
  credits are integers, never fractional. No floats, no Decimal-in-major-units.
- **Don't read provider credentials at import time.** Read through `billing_settings`
  at call time (tests and multi-tenant hosts change settings after import).
- **Don't edit `catalog.py` to change packages/plans.** Override
  `STAPEL_BILLING["CREDIT_PACKAGES"]` / `["PLANS"]` — the `*_BY_SLUG` views re-read
  config on every access.
- **Don't rewrite view bodies to change payload shapes.** Use the serializer seam
  (subclass + `request_serializer_class` / `response_serializer_class` + remount URL).
- **Don't mark a subscription cancelled locally when the provider call failed.**
  `SubscriptionCancelView` returns 502 and keeps local state — preserve that: the user
  must not believe billing stopped while the provider keeps charging.
- **Don't debit service-to-service without an `idempotency_key`.** Retries under
  at-least-once semantics will double-charge the wallet.
- **Don't pre-flight with a real `hold()` you then release.** Use `can_afford()` /
  `billing.can_afford`. Every released hold returns the credits as a *new*
  `hold_release` lot, so probing on each request fragments the wallet's lots without
  bound and slows every later spend.
- **Don't re-use a `hold()` idempotency key for a new operation.** A key belongs to one
  operation for the life of the wallet; once its hold is captured, `hold()` refuses
  (`HoldKeyResolvedError` / `hold_already_resolved`) instead of handing back a hold that
  reserves nothing. Re-using the key for a *retry* of the same operation after a release
  or expiry is the intended path — the hold is re-armed.
- **Don't hand out work for free when the wallet is short.** Either refuse (the default
  `debit()`), or serve it with `allow_partial=True` so the shortfall becomes a
  `CreditDebt` the next top-up collects. Unrecorded free service is indistinguishable
  from a bug, and nothing will ever collect it.
- **Don't write off a `CreditDebt` by hand, and don't drive a balance negative.** Debts
  are collected by `credit()` under the wallet's row lock; a hand-edited row moves
  credits with no ledger entry behind it.
- **Don't claw a refund back out of the wallet's other lots.** `claw_back_grant()`
  touches only the lots the refunded grant created; the rest becomes a debt. Anything
  else pays a refunded subscription back with credits the customer bought for cash.
- **Don't grant a plan bundle with a bare `credit()` in a loop.** Use
  `grant_plan_bundle()`: it claims `(wallet, plan, period)` under a unique constraint
  and dates the lot to the period. A loop that grants on its own will double-grant the
  first time it is re-run.
- **Don't grant a plan bundle for a Stripe-billed subscription.** The invoices already
  do it; the default entitlement resolver skips any `Subscription` carrying a
  `stripe_subscription_id`, and a custom resolver must too.

- **Don't take an amount, a merchant or a status from the client or a
  callback body.** Amounts come from the host's quote, the merchant from the
  quoted scope, the status from `fetch_payment`. A callback only says which
  object to re-read.
- **Don't settle a reference on `payment.needs_review`**, and don't settle
  without recording it (`record_settlement`): the payer and the cabinet read
  one settlement answer.
- **Don't store a merchant secret in a model field or a log line.** Resolve it
  per call (`MERCHANT_RESOLVER`); `Merchant.secret` is kept out of `repr`.

## App-layer override vs upstream contribution — rule of thumb

**App-layer override** (client-owned, no fork) when the change fits an extension point
above: a new payment backend (`PAYMENT_PROVIDER`), different packages/plans
(`CREDIT_PACKAGES` / `PLANS`), credentials, request/response payload shape
(serializer seams + URL remount), reacting to payments/subscriptions (connect to the
signals or subscribe to the comm events), extra billing-adjacent data (new app-layer
model with a FK).

**Upstream contribution** (Stapel-owned, via the contribution pipeline) when the change
alters module-owned contracts or invariants: new fields/indexes on `Wallet` /
`Transaction` / `Subscription` (migrations live here), new `TransactionType` or `Plan`
enum values, new webhook event types in `StripeWebhookView`'s routing, changes to the
`PaymentProvider` ABC surface, new emitted events or schema changes, ledger/idempotency
logic, new endpoints, bug fixes anywhere in this repo.

If a needed seam does not exist (e.g. a configurable webhook handler map or an
extensible `TransactionType`), the seam itself is an upstream contribution; the code
that plugs into it stays app-layer.
