# CONFIG.MD — stapel-billing

Config registry for **stapel-billing** (`static-scaffold-and-config.md` §2). One
row per configuration key the module reads, its **source** (`env` = the process
environment / the `STAPEL_BILLING` settings dict; `vault` = a credential that
belongs in the `stapel_core.secrets` provider seam), what it is for, whether it
is required, and its default.

Every key is read through `billing_settings` (`stapel_billing.conf.AppSettings`,
namespace `STAPEL_BILLING`). Resolution order per key: `settings.STAPEL_BILLING`
dict → a flat Django setting of the same name → environment variable → the
default below. `PAYMENT_PROVIDER` is the one CTO-facing config axis
(capability-config.md §16) and is `no_env`: it names the class that handles
money, so a same-named variable in a shared pod cannot swap it. `CREDIT_PACKAGES`
/ `PLANS` are catalog-override extension points; the `STRIPE_*` credentials
belong in the secrets seam.

Two rules the boolean keys add to that order: an environment value is text, not
truth (`bool("false")` is `True`), so the default-off `ALLOW_*` switches are on
only for `1` / `true` / `yes` / `on`, and the default-on
`STRICT_CHECKOUT_RECONCILIATION` gate is off only for `0` / `false` / `no` /
`off`. Anything else leaves the safe value in place. The `BILLING_*` route axes
(source `settings`) are never read from the environment at all: a host that
wants an environment switch reads its own variable and passes a real bool into
`STAPEL_BILLING`.

## stapel-billing

| Key | Source | Purpose | Required | Default |
|-----|--------|---------|----------|---------|
| PAYMENT_PROVIDER | env | axis: dotted path to a `PaymentProvider` — which processor handles checkout, subscriptions and webhooks. `None` (set explicitly in `STAPEL_BILLING`) = this host sells no credits: credit-purchase endpoints answer 501 `error.501.credit_purchases_disabled`, `E104` does not apply (since 0.26.1). Never read from the environment. | no | stapel_billing.providers.stripe.StripeProvider |
| STRIPE_SECRET_KEY | vault | Stripe API key for the default provider, read lazily per call. Empty = the provider is unconfigured: checkout/portal/cancel refuse and boot check `E104` fails. | no | (empty) |
| STRIPE_WEBHOOK_SECRET | vault | Stripe webhook signature secret, read lazily per call. Without it no inbound webhook verifies. | no | (empty) |
| CREDIT_PACKAGES | env | extension point: the one-off credit package catalog (list of dicts or `CreditPackage` instances). Stripe builds `price_data` inline per checkout, so there are no price ids to keep in sync. | no | catalog.DEFAULT_CREDIT_PACKAGES (starter/standard/bulk) |
| PLANS | env | extension point: the subscription plan catalog (list of dicts or `PlanCatalogEntry` instances), each entry carrying the `entitlements` map `billing.check_entitlement` answers from. | no | catalog.DEFAULT_PLANS (free/pro/team/enterprise) |
| CHECKOUT_SUCCESS_URL | env | fallback checkout success redirect when the request carries none. Empty → derived from the flat `FRONTEND_URL`; with neither, the request fails with `error.400.redirect_url_not_configured`. | no | (empty) |
| CHECKOUT_CANCEL_URL | env | same resolution for the checkout cancel redirect. | no | (empty) |
| PORTAL_RETURN_URL | env | same resolution for the customer-portal return URL. With neither it nor `FRONTEND_URL` set while plans are sold: `W115`. | no | (empty) |
| CLOSURE_SUBSCRIPTION_CANCEL | env | when an account closure starts (`user.deletion_initiated`), its provider subscription is stopped `period_end` (no renewal; undone when the closure is cancelled) or `immediate` (cannot be undone). Another value is `E116` and reads as the default. | no | period_end |
| ERASURE_SUBSCRIPTION_CANCEL | env | before an erasure blanks the provider ids, the subscription is ended `immediate` or set to end at `period_end`. The erasure waits until the provider confirms. Another value is `E116` and reads as the default. | no | immediate |
| CHECKOUT_LEASE_SECONDS | env | how long one plan checkout request holds the user's lease while it asks the provider for a session; an older lease is taken for a crashed request's and collected. One provider call takes up to ~242 s at stripe-python 11 (3 attempts × 80 s timeout, plus backoff), and the expiry of each open session runs before the create. A request faster than the lease is the only one that asks the provider for a session; a slower one may be joined by a second request, and then expires its own session and does not return its URL. | no | 300 |
| CHECKOUT_SESSION_TTL_SECONDS | env | lifetime of a plan checkout session at the provider, held to 1800..86400 seconds. Unset: the provider's default (24 hours at Stripe). Open-session rows are dropped 10 minutes after it. A row can be dropped while its session is still payable when this setting is lowered while longer sessions are open, or when a third-party adapter keeps sessions longer than 24 hours: that is the documented residual "two payable sessions", which the duplicate-subscription safeguard catches. | no | (unset) |
| REDIRECT_ALLOWED_ORIGINS | env | exact origins (`"https://app.example.com"`) a REQUEST-supplied redirect may point at, on top of the three fallbacks' origins and `FRONTEND_URL`. Anything else is refused — the processor renders the link, so an unchecked one is a phishing hop. | no | [] |
| ALLOW_UNVALIDATED_REDIRECT_URLS | env | escape hatch: forward request-supplied redirect URLs unchecked. That is an authenticated open redirect; check `W102` says so on every boot. | no | false |
| ENTITLEMENT_KEYS | env | feature keys this deployment recognises, on top of the shipped ladder's. A key outside the vocabulary is denied at runtime (`unknown_key`) and fails boot check `E101` when a configured plan mentions it — a typo must not hand out a paid feature. | no | [] |
| ALLOW_UNKNOWN_ENTITLEMENT_KEYS | env | escape hatch: allow an unrecognised entitlement key again (silences `E101`, reported by `W101`). | no | false |
| ALLOW_UNKNOWN_PLAN_SLUGS | env | escape hatch: treat a plan slug missing from `PLANS` as "no ceilings" again instead of denying (silences `E102`). | no | false |
| ALLOW_UNCONFIGURED_PAYMENT_PROVIDER | env | escape hatch for a developer's machine: let an unconfigured provider answer with dev placeholders instead of refusing (silences `E104`, reported by `W104`). | no | false |
| STRIPE_WEBHOOK_HANDLERS | env | extension point: Stripe event type → handler (callable, dotted path, or `None` to switch a built-in off), merged OVER `webhooks.BUILTIN_STRIPE_HANDLERS`, last-wins per type. A host reacts to a new event, or replaces a built-in reaction, without forking `StripeWebhookView`; signature, idempotency claim and processed mark stay the view's. An entry that does not resolve is boot check `E106`. | no | {} |
| STRIPE_LOOKUP_USES_SDK_HTTP_CLIENT | env | `True` sends the refund webhook's invoice-payment lookup through the SDK's `stripe.default_http_client` (its timeout, retries and redirects apply) instead of the lookup's own session with an 8-second deadline; while that client is still `None` the own session is used. The subscription calls of an account closure or erasure follow the same switch, never with a retry. | no | False |
| STRICT_CHECKOUT_RECONCILIATION | env | reconcile the processor's checkout object (mode, payment status, currency, amount vs. catalog price, buyer) before granting. Off takes the session's metadata on faith. | no | true |
| HOLD_DEFAULT_TTL_SECONDS | env | how long a `services.hold()` reservation stays valid when the caller sets no deadline — the bound on how long a crashed pipeline can keep a customer's credits reserved. `expire_holds` releases holds past it. 0 (or None) = never sweep, which is a decision, not a default. | no | 3600 |
| PLAN_BUNDLE_ENTITLEMENTS | env | seam: dotted path to a zero-argument callable yielding `{"user_id": ..., "plan": <slug>}` rows (or `(user_id, plan_slug)` pairs) — who receives a plan bundle that no payment provider grants. Driven by `tasks.grant_plan_bundles`. Never read from the environment: it decides who is handed free credits. Plan membership is HOST knowledge; the default only fits hosts that keep the plan on the local `Subscription` row. | no | stapel_billing.services.default_plan_bundle_entitlements |
| LEGACY_IDEMPOTENCY_JSON_LOOKUP | env | keep answering the pre-0.11.0 spelling of the retry key (`metadata->>'idempotency_key'`, an unindexed scan of the wallet's whole transaction history) after the indexed `Transaction.idempotency_key` column misses. Turn it off ONLY after backfilling that column — before the backfill, every pre-0.11.0 key becomes a fresh charge. | no | true |
| INTERNAL_ACCOUNT_POLICY | env | what happens when one of the deployment's OWN people uses the product: `charge` (billed like anybody else) or `meter_only` (the ledger row is still written, with its type, description and metadata, at `credits_delta = 0` and `metadata.waived_credits` = what it would have cost). `meter_only` keeps the charge path under test and internal usage countable without inventing a `CreditDebt` nobody intends to collect. Off by default: "staff" is not a synonym for "ours" in every deployment. An unrecognised spelling reads as `charge`. | no | charge |
| INTERNAL_ACCOUNT_RESOLVER | env | seam: dotted path to `callable(user) -> bool` — who counts as internal. Never read from the environment: it decides who is served without being charged. A resolver that raises answers False (the account is charged). | no | stapel_billing.internal.staff_is_internal |
| REFERENCE_TYPES | settings | seam (merge registry, never from the environment): `{reference_type: {quote_function \| quote_callable, allow_repeat_payments, single_item_only}}` — what a reference payment may pay for and how billing quotes it server-side. `single_item_only: true` refuses the type inside a multi-item payment (400 `error.400.payment_items_single_only`; since 0.26.1). | no | {} |
| REFERENCE_PROVIDERS | settings | seam (merge registry, never from the environment): `{name: dotted PaymentProvider}` over the registered adapters and the built-ins (`mock`, `stripe`). | no | {} |
| MERCHANT_RESOLVER | settings | seam: dotted `callable(scope_key) -> Merchant \| mapping \| None` — whose account a scope's payments go to. Never read from the environment. | no | stapel_billing.merchants.settings_merchant_resolver |
| MERCHANTS | settings | per-scope merchants for the default resolver: `{scope_key \| "*": {provider, account_id, secret_env, methods, enabled, test, recipient_name, currency, options, desk_ref}}`. Never read from the environment as a whole; each `secret_env` names a variable read per call — that variable is the merchant's API secret (vault): never stored in the database, never logged. `desk_ref` (optional, at most 64 characters, never a secret) is the host's id of the cash desk, copied onto each payment with `recipient_name` at creation. | no | {} |
| PAYMENT_SCOPE_PROVIDER | settings | seam: dotted path to a `PaymentScopeProvider` (`has_capability(request, scope_key, capability)`) — who sees a scope's payments and refunds them. Default: staff only. | no | stapel_billing.payments.StaffPaymentScopeProvider |
| PAYMENTS_VIEW_CAPABILITY | env | capability asked for a scope's payment list and other people's payments. | no | billing.payments.view |
| PAYMENTS_REFUND_CAPABILITY | env | capability asked for a refund. | no | billing.payments.refund |
| PAYMENT_RETURN_URL | env | fallback return URL after the provider page. Empty → `FRONTEND_URL/billing/payments`. | no | (empty) |
| PAYMENT_RETURN_URL_PREFIXES | settings | exact prefixes (an app deep link) a request-supplied return URL may start with, besides the redirect origin allowlist. | no | [] |
| PAYMENT_POLL_FIRST_SECONDS | env | first provider check after creation; then doubling. Also the lease one caller holds while it takes an unanswered payment to the provider: keep it above the adapter's HTTP timeout. | no | 60 |
| PAYMENT_POLL_MAX_INTERVAL_SECONDS | env | ceiling of the polling backoff. | no | 1800 |
| PAYMENT_POLL_GIVE_UP_SECONDS | env | the horizon: this long after creation an open payment with a provider object slows into the tail (logged as an error); a payment that saw a desk mismatch and was not measured through its desk since is then flagged `desk_unreachable` (a pending refund likewise, on its payment). A payment the provider never answered expires (`provider_unconfirmed`) at this horizon or after 23 h, whichever is first; a provider object found for it later (`late_submit`) is polled until final, its horizon counted from when it turned up. | no | 259200 |
| PAYMENT_POLL_TAIL_INTERVAL_SECONDS | env | past the horizon, a payment or pending refund is asked this often (at least `PAYMENT_POLL_FIRST_SECONDS`). | no | 21600 |
| PAYMENT_POLL_TAIL_SECONDS | env | how long the tail lasts after a row entered it. No final answer by then: the row keeps its state and its payment is flagged `needs_review` / `poll_gave_up`. `0` = give up at the horizon. | no | 2592000 |
| PAYMENT_POLL_TAIL_BATCH | env | tail rows (payments, then refunds) one poll run asks at most, after every live row. | no | 20 |
| PAYMENT_CLAIM_LOCK_TIMEOUT_MS | env | Postgres only: how long a late success waits to take back a reference another payment's open transaction is claiming. Past it the reference stays with that payment, the late success is still booked `succeeded` and flagged `late_success`, and the other payment is flagged `repeat_reference_payment` if it succeeds. Also bounds the plan checkout's wait for the buyer's subscription row lock (`409 checkout_in_progress` after a second loss). | no | 200 |
| PAYMENT_DESK_CHANGE_GRACE_SECONDS | env | a payment whose desk differs from the scope's live merchant is not sent to the provider and is re-checked at every attempt; after this long it is also flagged `needs_review` / `desk_changed` (information; at most one fact per payment per 24 h, a later episode inside them is not notified; it resumes by itself and the flag clears when the desk matches inside the horizons; not measured through the desk by its horizon, `desk_unreachable`). | no | 3600 |
| PAYMENT_POLL_BATCH | env | payments one poll run asks the provider about at most; besides them, every run compares up to ten times this many rows waiting for their desk (no provider call). | no | 100 |
| PAYMENT_POLL_BUDGET_SECONDS | env | seconds one poll run may take before it stops (`truncated`). | no | 50 |
| PAYMENT_REFRESH_MIN_SECONDS | env | how often a payer's `?refresh=true` may ask the provider. | no | 10 |
| HELD_PAYMENT_POLICY | env | a payment the provider holds for capture: `capture` (take it when the amount matches) or `wait` (let the provider release it at its deadline). | no | capture |
| CANCEL_SURVEY | env | `subscription/cancel` accepts, validates and stores why the subscriber leaves. | no | false |
| CANCEL_SURVEY_REQUIRED | env | refuse a cancel without a valid reason. Needs `CANCEL_SURVEY` (`E117`). Does not cover the provider's own portal: disable cancellation there. | no | false |
| CANCEL_SURVEY_REASONS | settings | the accepted reason codes in display order, each `[a-z][a-z0-9_]{0,63}`. Never read from the environment. | no | quality, price_or_limits, no_longer_needed, missing_features, technical_issues, switched_service, other |
| CANCEL_SURVEY_COMMENT_REQUIRED | env | an answer needs a comment. Needs `CANCEL_SURVEY` (`E117`). | no | false |
| CANCEL_SURVEY_COMMENT_MIN_LENGTH | env | shortest comment after trimming, applied while a comment is required. | no | 10 |
| CANCEL_SURVEY_COMMENT_MAX_LENGTH | env | longest comment after trimming, always applied. | no | 2000 |
| BILLING_CREDITS | settings | route axis: `wallet`, `wallet/transactions`. Off: 404, absent from the schema, `GET capabilities` reports `credits.wallet: false`. Never read from the environment. | no | true |
| BILLING_CREDIT_PURCHASES | settings | route axis: `checkout` (packages and plans) and `checkout/simulate`. Needs `BILLING_CREDITS` (`E111`). The portal, `subscription` and `subscription/cancel` stay mounted. Never read from the environment. | no | true |
| BILLING_STRIPE_WEBHOOK | settings | route axis: `webhooks/stripe`. Never read from the environment. | no | true |
| BILLING_INTERNAL_API | settings | route axis: `internal/debit`. The `billing.debit` / `billing.credit` comm Functions are not routes and stay. Never read from the environment. | no | true |
| BILLING_REFERENCE_PAYMENTS | settings | route axis: every `payments/...` route (create, lists, options, quote, detail and refresh, refund, provider callbacks, the mock driver) and the `billing-poll-payments` entry of `get_billing_beat_schedule()`. Off while `MERCHANTS`, `MERCHANT_RESOLVER`, `REFERENCE_TYPES` or `REFERENCE_PROVIDERS` is configured fails the boot (`E110`). Off by default since 0.29.0. Never read from the environment. | no | false |

## Scheduling (not a settings key, but required configuration)

`stapel_billing.tasks.get_billing_beat_schedule()` must be spread into the host's
`CELERY_BEAT_SCHEDULE` (or its four plain callables run from cron). Credits are
granted with an expiry that only becomes real because `expire_credit_lots` runs;
abandoned reservations only come back because `expire_holds` runs. System check
`stapel_billing.W105` reports a beat-driven host that schedules neither.

Since 0.11.0 the schedule carries a fourth worker, `grant_plan_bundles`: the
plan bundles that no payment provider sells. Every other grant path in this
module runs off a Stripe webhook, so a free tier — which has no Stripe
subscription — was handed nothing at all, however many credits its catalogue
entry advertised. The grant is idempotent per (wallet, plan, period), so the
worker is safe to run daily and safe to run by hand. System check
`stapel_billing.W106` reports a beat-driven host whose default plan bundles
credits with no worker scheduled to hand them over.

Since 0.26.0 it also carries `poll_payments` (every minute): the safety net
under provider callbacks for reference payments. The entry
(`billing-poll-payments`) is in the factory's schedule unless you pass
`reference_payments=False`; the task does nothing while
`BILLING_REFERENCE_PAYMENTS` is off. System check `stapel_billing.E112` reports
a beat-driven host with the axis on and no entry for `poll_payments`.

### Host wiring for non-Stripe plans

The "who is entitled" question is the seam, because plan membership is the
host's fact, not this module's:

```python
STAPEL_BILLING = {
    # Default: reads the local Subscription row, skipping anything with a
    # stripe_subscription_id (the invoices already grant those).
    "PLAN_BUNDLE_ENTITLEMENTS": "myproject.billing.who_gets_credits",
}

# myproject/billing.py
def who_gets_credits():
    for org in Organisation.objects.filter(contract__active=True):
        yield {"user_id": org.owner_id, "plan": org.contract.plan_slug}
```

A host that assigns a plan at signup can also grant that period's bundle on
the spot — the sweep will not grant it twice:

```python
from stapel_billing import services

services.grant_plan_bundle(user=user, plan_slug="free")
```
