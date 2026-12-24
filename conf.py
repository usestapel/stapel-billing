"""Settings namespace for stapel-billing.

All configuration is read through ``billing_settings`` (lazily, at call
time) instead of module-level ``os.getenv`` — so tests and host projects
can override any key via ``settings.STAPEL_BILLING``, a flat Django
setting of the same name, or an environment variable::

    STAPEL_BILLING = {
        "PAYMENT_PROVIDER": "myproject.billing.MyProvider",
        "STRIPE_SECRET_KEY": "sk_live_...",
        "CREDIT_PACKAGES": [
            {"slug": "mini", "name": "Mini", "credits": 100, "price_cents": 200},
        ],
        "PLANS": [...],
    }

``PAYMENT_PROVIDER`` is resolved with import_string — the dotted-path
escape hatch that makes the payment backend swappable without forking.
"""
from stapel_core.conf import AppSettings

from . import catalog as _catalog

#: AppSettings-shaped literal dict (capability-config.md §2): a top-level
#: DEFAULTS lets the capabilities.json emitter introspect axis keys/kinds
#: without re-parsing the AppSettings() call.
DEFAULTS = {
    # Dotted path to a stapel_billing.providers.base.PaymentProvider subclass
    # that sells credit packages and plans. ``None`` (set explicitly) means
    # "this host sells no credits": credit-purchase endpoints refuse with
    # error.501.credit_purchases_disabled and E104 does not apply; wallets
    # and reference payments work as usual.
    "PAYMENT_PROVIDER": "stapel_billing.providers.stripe.StripeProvider",
    # Read lazily at call time (never frozen at import).
    "STRIPE_SECRET_KEY": "",
    "STRIPE_WEBHOOK_SECRET": "",
    # Catalog overrides: lists of dicts (converted to the catalog
    # dataclasses) or dataclass instances. Defaults live in catalog.py.
    "CREDIT_PACKAGES": _catalog.DEFAULT_CREDIT_PACKAGES,
    "PLANS": _catalog.DEFAULT_PLANS,
    # Fallback redirect targets for Stripe Checkout / customer portal,
    # used when the request does not carry them. Empty by default;
    # when unset the fallback is derived from the flat FRONTEND_URL
    # setting, and with neither configured the request is rejected
    # with error.400.redirect_url_not_configured (no placeholder
    # domains, ever).
    "CHECKOUT_SUCCESS_URL": "",
    "CHECKOUT_CANCEL_URL": "",
    "PORTAL_RETURN_URL": "",
    # How a closing account's subscription is stopped at the provider:
    # "period_end" (no renewal; undone when the closure is cancelled) or
    # "immediate". CLOSURE_ applies when the closure starts
    # (user.deletion_initiated), ERASURE_ before an erasure blanks the
    # provider ids. An unknown value is E116 and reads as the default.
    "CLOSURE_SUBSCRIPTION_CANCEL": "period_end",
    "ERASURE_SUBSCRIPTION_CANCEL": "immediate",
    # A plan checkout holds a per-user lease while it asks the provider for
    # a session; a lease older than this is taken for a crashed request's
    # and collected. One provider call can take up to ~242 s at
    # stripe-python 11 (3 attempts x 80 s timeout, plus backoff), and the
    # expiry of each open session runs before the create, so a request can
    # outlive the lease: then a second request may create a session, and
    # the slow one expires its own and does not return its URL.
    "CHECKOUT_LEASE_SECONDS": 300,
    # Lifetime of a plan checkout session at the provider, in seconds
    # (1800 to 86400). None: the provider's default (24 hours at Stripe).
    "CHECKOUT_SESSION_TTL_SECONDS": None,
    # Where a person manages their card and their plan. Used ONLY as the
    # call to action in the billing notifications (notifications.py): the
    # "update your payment method" button on a declined charge, and the
    # "keep my subscription" button on one that will not renew. Empty by
    # default and empty means NO BUTTON — a recoverable declined card must
    # not be turned into a support ticket by a link that 404s. Unlike the
    # three redirect settings above it is never sent to the provider and is
    # not subject to redirects.py validation, because it is this host
    # telling its own customers where its own page is.
    "BILLING_PAGE_URL": "",
    # How old a payment fact may be and still produce a letter. The send-once
    # claim only silences a redelivery of something ALREADY notified, and no
    # payment taken before 0.14.0 has a claim row — the code that writes them
    # is the code that was missing. So a replayed outbox row from before the
    # fix is indistinguishable, to the claim table, from a payment that just
    # happened, and would mail a receipt for a three-week-old charge.
    #
    # 0 or None switches the gate off: the deliberate hatch for a host that
    # has decided to backfill. Seven days by default — an outbox a week behind
    # is an incident a human should decide about, not a queue that should
    # quietly start mailing. See notifications.staleness_refusal.
    "NOTIFY_MAX_AGE_SECONDS": 7 * 24 * 3600,
    # Exact origins ("https://app.example.com") a REQUEST-supplied redirect
    # target may point at, on top of the origins of the three fallbacks
    # above and of FRONTEND_URL. See redirects.py.
    "REDIRECT_ALLOWED_ORIGINS": [],
    # Escape hatch: forward request-supplied redirect URLs to the provider
    # unchecked. That is an authenticated open-redirect surface — a host
    # only turns it on to buy time while it declares its origins.
    "ALLOW_UNVALIDATED_REDIRECT_URLS": False,
    # Feature keys the deployment recognises, on top of the ones the
    # built-in plan ladder declares. An entitlement key outside this
    # vocabulary is denied at runtime and rejected by a system check when
    # a configured plan mentions it — a typo must not hand out a feature.
    "ENTITLEMENT_KEYS": [],
    # Escape hatch: restore the pre-hardening behaviour where an
    # unrecognised entitlement key was ALLOWED.
    "ALLOW_UNKNOWN_ENTITLEMENT_KEYS": False,
    # Escape hatch: restore the pre-hardening behaviour where a plan slug the
    # catalogue does not contain (a retired/renamed plan still on a live
    # Subscription row, or a default plan outside the host's own ladder)
    # carried NO entitlements — which read as "no ceiling configured" and made
    # every paid feature unrestricted for that user. See entitlements.py.
    "ALLOW_UNKNOWN_PLAN_SLUGS": False,
    # Escape hatch: let an UNCONFIGURED payment provider answer with dev
    # placeholders (a fake checkout URL and session id, a fake portal link, a
    # cancel that cancels nothing) instead of refusing. Only ever right on a
    # developer's machine: everywhere else it makes the service report
    # payments that no payment system has heard of. Boot check E104 refuses a
    # deployment whose provider has no credentials; W104 reports this hatch.
    "ALLOW_UNCONFIGURED_PAYMENT_PROVIDER": False,
    # How long a credit reservation (services.hold) stays valid when the
    # caller does not set its own deadline. The crash-safety bound: a
    # pipeline that dies between the hold and the answer locks a customer's
    # credits for at most this long. 0 (or None) means "never sweep", which
    # is a decision, not a default.
    "HOLD_DEFAULT_TTL_SECONDS": 3600,
    # Stripe webhook routing overlay, merged OVER
    # webhooks.BUILTIN_STRIPE_HANDLERS (last-wins per event type — the same
    # canon as STAPEL_NOTIFICATIONS["TYPES"]). {"<stripe event type>":
    # callable | "dotted.path" | None}, where None switches a built-in off.
    # A host adds an event type or replaces a built-in reaction without
    # forking StripeWebhookView; signature verification, the idempotency
    # claim and the processed mark stay the view's and wrap every handler.
    "STRIPE_WEBHOOK_HANDLERS": {},
    # The invoice-payment lookup a refund webhook may make uses its own HTTP
    # session with a short overall deadline. True sends it through the
    # SDK's stripe.default_http_client instead (a host that configured its
    # own client there); that client's timeout and retries then apply. The
    # subscription calls of an account closure or erasure follow the same
    # switch, never with a retry.
    "STRIPE_LOOKUP_USES_SDK_HTTP_CLIENT": False,
    # Who is entitled to a plan bundle that no payment provider grants —
    # the free tier, an invoiced enterprise agreement, a plan the host
    # assigns from its own admin. A dotted path to a zero-argument callable
    # yielding {"user_id": ..., "plan": <slug>} mappings (or (user_id,
    # plan_slug) pairs); driven by the stapel_billing.tasks.
    # grant_plan_bundles worker. Plan membership is HOST knowledge — the
    # default below is only right for hosts that keep the plan on the local
    # Subscription row (see services.default_plan_bundle_entitlements).
    "PLAN_BUNDLE_ENTITLEMENTS": (
        "stapel_billing.services.default_plan_bundle_entitlements"
    ),
    # Keep answering the pre-0.11.0 spelling of the idempotency key
    # (metadata->>'idempotency_key', an unindexed JSON scan over the
    # wallet's whole transaction history) after the indexed column lookup
    # misses. Expand-only: rows written before 0.11.0 have the key ONLY in
    # metadata, so turning this off before backfilling
    # Transaction.idempotency_key would make old keys re-charge.
    "LEGACY_IDEMPOTENCY_JSON_LOOKUP": True,
    # Reconcile the provider's checkout object (mode, payment status,
    # currency, amount, owner) against the catalog before granting credits
    # or a plan. Off means the provider's metadata is taken on faith.
    "STRICT_CHECKOUT_RECONCILIATION": True,
    # What happens when one of the deployment's OWN people uses the product:
    # "charge" (the default — they are billed like anybody else) or
    # "meter_only" (the spend is recorded at zero cost, so the run is still
    # visible and the charge path still runs, but no credits move and no
    # debt is opened). See internal.py for why metered-but-not-charged is
    # the shape, and why the default is off.
    "INTERNAL_ACCOUNT_POLICY": "charge",
    # Who counts as internal: a dotted path to callable(user) -> bool.
    # Defaults to Django's own is_staff/is_superuser.
    "INTERNAL_ACCOUNT_RESOLVER": "stapel_billing.internal.staff_is_internal",
    # Lot sources that do NOT travel when one account is folded into another
    # (``user.merged``). A grant is given to an ACCOUNT — a signup bonus, a
    # trial — so moving it would let anyone mint throwaway accounts and merge
    # their grants into one wallet. Unspent credits from these lots (and
    # credits a released hold returned to them) are expired on the merged
    # wallet instead of moved; the survivor keeps its own grants. An empty
    # list moves every lot.
    "MERGE_FORFEIT_LOT_SOURCES": ["grant"],
    # ── Reference payments (payments.py, since 0.26.0) ──────────────────
    # MERGE registry {reference_type: {quote_function | quote_callable,
    # allow_repeat_payments?}}. A type not declared here cannot be paid for.
    "REFERENCE_TYPES": {},
    # MERGE registry {name: dotted path to a PaymentProvider} over the
    # registered adapters and the built-in "mock"; a merchant names its
    # provider by key (providers/registry.py).
    "REFERENCE_PROVIDERS": {},
    # callable(scope_key) -> Merchant | mapping | None. The default reads
    # MERCHANTS below; secrets come from the environment per call.
    "MERCHANT_RESOLVER": "stapel_billing.merchants.settings_merchant_resolver",
    # {scope_key | "*": {provider, account_id, secret_env, methods, enabled,
    # test, recipient_name, currency, options}} for the default resolver.
    "MERCHANTS": {},
    # Who may see a scope's payments and refund them: dotted path to a
    # payments.PaymentScopeProvider (has_capability(request, scope_key, cap)).
    "PAYMENT_SCOPE_PROVIDER": "stapel_billing.payments.StaffPaymentScopeProvider",
    "PAYMENTS_VIEW_CAPABILITY": "billing.payments.view",
    "PAYMENTS_REFUND_CAPABILITY": "billing.payments.refund",
    # Where the payer returns after the provider page when the request names
    # no return_url. Empty -> FRONTEND_URL + "/billing/payments".
    "PAYMENT_RETURN_URL": "",
    # Exact prefixes a request-supplied return_url may start with on top of
    # the redirect origin allowlist — the app deep link ("acme://payments/").
    "PAYMENT_RETURN_URL_PREFIXES": [],
    # Polling for lost callbacks: first check this many seconds after
    # creation, then doubling up to the ceiling; past GIVE_UP a payment or
    # refund with a provider object is asked every TAIL_INTERVAL for TAIL
    # more seconds, at most TAIL_BATCH of them per run after every live row;
    # no final answer by then flags the payment needs_review / poll_gave_up.
    "PAYMENT_POLL_FIRST_SECONDS": 60,
    "PAYMENT_POLL_MAX_INTERVAL_SECONDS": 1800,
    "PAYMENT_POLL_GIVE_UP_SECONDS": 3 * 24 * 3600,
    "PAYMENT_POLL_TAIL_INTERVAL_SECONDS": 6 * 3600,
    "PAYMENT_POLL_TAIL_SECONDS": 30 * 24 * 3600,
    "PAYMENT_POLL_TAIL_BATCH": 20,
    # How long a late success waits (Postgres lock_timeout) to take back a
    # reference another payment's open transaction is claiming; past it the
    # reference stays with that payment and the pair is flagged.
    "PAYMENT_CLAIM_LOCK_TIMEOUT_MS": 200,
    # A payment whose desk differs from the scope's live merchant is not sent
    # to the provider; past this many seconds of mismatch it is also flagged
    # needs_review / desk_changed (information; it resumes on a match).
    "PAYMENT_DESK_CHANGE_GRACE_SECONDS": 3600,
    # One poll run stops after this many payments or seconds (whichever first).
    "PAYMENT_POLL_BATCH": 100,
    "PAYMENT_POLL_BUDGET_SECONDS": 50,
    # A payer's "refresh status" asks the provider at most this often.
    "PAYMENT_REFRESH_MIN_SECONDS": 10,
    # A payment the provider HOLDS for capture although it was created to be
    # taken at once: "capture" (take it when the amount matches — the payer
    # already paid) or "wait" (leave it pending; the provider releases it at
    # its own deadline). Provider adapters map their held status onto this.
    "HELD_PAYMENT_POLICY": "capture",
    # ── Cancellation survey (cancellation.py) ───────────────────────────
    # POST subscription/cancel accepts and stores why the subscriber leaves.
    "CANCEL_SURVEY": False,
    # Refuse a cancel without a valid reason code. Needs CANCEL_SURVEY.
    "CANCEL_SURVEY_REQUIRED": False,
    # The codes a client may send, in display order: [a-z][a-z0-9_]{0,63}.
    # Labels are the client's.
    "CANCEL_SURVEY_REASONS": [
        "quality",
        "price_or_limits",
        "no_longer_needed",
        "missing_features",
        "technical_issues",
        "switched_service",
        "other",
    ],
    # An answer must carry a comment of at least MIN_LENGTH characters after
    # trimming. While this is off a comment may be absent or shorter.
    "CANCEL_SURVEY_COMMENT_REQUIRED": False,
    "CANCEL_SURVEY_COMMENT_MIN_LENGTH": 10,
    "CANCEL_SURVEY_COMMENT_MAX_LENGTH": 2000,
    # ── Route axes: which blocks of the HTTP surface exist ──────────────
    # A block whose axis is off is not mounted: 404, absent from the OpenAPI
    # schema, reported false by GET v1/capabilities. Existing surfaces stay
    # on; reference payments are off until the host turns them on. Read from
    # this namespace or a flat Django setting, never from the environment
    # (SURFACE_AXES below): a host that wants an env switch reads its own env
    # and passes a real bool here.
    #
    # wallet, wallet/transactions.
    "BILLING_CREDITS": True,
    # checkout (credit packages and plans) and the staff checkout/simulate.
    # Needs BILLING_CREDITS (E111).
    "BILLING_CREDIT_PURCHASES": True,
    # webhooks/stripe.
    "BILLING_STRIPE_WEBHOOK": True,
    # internal/debit (service-to-service).
    "BILLING_INTERNAL_API": True,
    # Every payments/... route (create, list, options, quote, scope, detail
    # with its refresh, refund, provider callbacks, the mock driver) and the
    # billing-poll-payments beat entry. Off while MERCHANTS, MERCHANT_RESOLVER,
    # REFERENCE_TYPES or REFERENCE_PROVIDERS is configured is E110.
    "BILLING_REFERENCE_PAYMENTS": False,
}

#: The route axes (see DEFAULTS). Booleans are env-closed: an environment
#: value is a string, and "false" is truthy.
SURFACE_AXES = (
    "BILLING_CREDITS",
    "BILLING_CREDIT_PURCHASES",
    "BILLING_STRIPE_WEBHOOK",
    "BILLING_INTERNAL_API",
    "BILLING_REFERENCE_PAYMENTS",
)

billing_settings = AppSettings(
    "STAPEL_BILLING",
    defaults=DEFAULTS,
    import_strings=(
        "PAYMENT_PROVIDER",
        "PLAN_BUNDLE_ENTITLEMENTS",
        "INTERNAL_ACCOUNT_RESOLVER",
        "MERCHANT_RESOLVER",
        "PAYMENT_SCOPE_PROVIDER",
    ),
    # PAYMENT_PROVIDER decides which class handles money — checkout,
    # subscriptions, webhook verification. The name is generic enough that a
    # same-named env var in a shared pod or compose file could swap it
    # silently, so it resolves from the namespace dict, a flat Django setting
    # or the default only (the gateway and workspaces apply the same rule to
    # their own seams).
    # PLAN_BUNDLE_ENTITLEMENTS decides who is handed free credits every
    # period, so it gets the same treatment for the same reason: a
    # same-named env var in a shared pod must not be able to redirect it.
    # INTERNAL_ACCOUNT_RESOLVER decides who is served without being
    # charged, which is the same kind of authority: it resolves from the
    # namespace dict, a flat Django setting or the default only. The POLICY
    # beside it is deliberately NOT in this list — turning the switch on for
    # a stand is exactly the kind of thing an env var is for, and it can
    # only ever apply to accounts the (non-env) resolver already names.
    no_env=(
        "PAYMENT_PROVIDER",
        "PLAN_BUNDLE_ENTITLEMENTS",
        "INTERNAL_ACCOUNT_RESOLVER",
        # Where money goes and who may see it: same authority, same rule.
        "MERCHANT_RESOLVER",
        "MERCHANTS",
        "REFERENCE_TYPES",
        "REFERENCE_PROVIDERS",
        "PAYMENT_SCOPE_PROVIDER",
        # A list; a variable of this name must not break the cancel.
        "CANCEL_SURVEY_REASONS",
        *SURFACE_AXES,
    ),
)

#: Values an environment variable may spell "yes" with. AppSettings resolves
#: env vars as raw strings (it has no per-key type) and the switches below are
#: consumed as bare truth values, so ``bool("false")`` is True — an operator
#: who set ``ALLOW_UNKNOWN_ENTITLEMENT_KEYS=false`` to turn the hatch OFF used
#: to turn it ON, and re-arm the BILL-02 open redirect the same way. Anything
#: not in this set is False.
_TRUTHY = {"1", "true", "yes", "on"}

#: The mirror image, for switches whose *safe* value is True: only an explicit
#: "no" turns them off. An unrecognised spelling keeps the gate closed rather
#: than degrading to "off", which is how a deployment ends up believing it has
#: a gate it does not have.
_FALSY = {"0", "false", "no", "off"}


def _opened(key: str) -> bool:
    """A default-off switch: on only when something explicitly says so."""
    value = getattr(billing_settings, key)
    if isinstance(value, str):
        return value.strip().lower() in _TRUTHY
    return bool(value)


def _closed_unless_denied(key: str) -> bool:
    """A default-on gate: off only when something explicitly says so."""
    value = getattr(billing_settings, key)
    if isinstance(value, str):
        return value.strip().lower() not in _FALSY
    return bool(value)


def allow_unvalidated_redirect_urls() -> bool:
    """``ALLOW_UNVALIDATED_REDIRECT_URLS`` as a bool (see :data:`_TRUTHY`)."""
    return _opened("ALLOW_UNVALIDATED_REDIRECT_URLS")


def allow_unknown_entitlement_keys() -> bool:
    """``ALLOW_UNKNOWN_ENTITLEMENT_KEYS`` as a bool (see :data:`_TRUTHY`)."""
    return _opened("ALLOW_UNKNOWN_ENTITLEMENT_KEYS")


def allow_unknown_plan_slugs() -> bool:
    """``ALLOW_UNKNOWN_PLAN_SLUGS`` as a bool (see :data:`_TRUTHY`)."""
    return _opened("ALLOW_UNKNOWN_PLAN_SLUGS")


def credit_purchases_disabled() -> bool:
    """True when the host declared it has no credit-purchase provider.

    Only an explicit ``None`` says so. ``PAYMENT_PROVIDER`` is ``no_env``,
    so the declaration comes from ``settings.STAPEL_BILLING`` or a flat
    Django setting; a host that sets nothing keeps the Stripe default and
    its E104.
    """
    return billing_settings.PAYMENT_PROVIDER is None


def allow_unconfigured_payment_provider() -> bool:
    """``ALLOW_UNCONFIGURED_PAYMENT_PROVIDER`` as a bool (see :data:`_TRUTHY`)."""
    return _opened("ALLOW_UNCONFIGURED_PAYMENT_PROVIDER")


def cancel_survey_on() -> bool:
    """``CANCEL_SURVEY`` as a bool (see :data:`_TRUTHY`)."""
    return _opened("CANCEL_SURVEY")


def cancel_survey_required() -> bool:
    """``CANCEL_SURVEY_REQUIRED`` as a bool (see :data:`_TRUTHY`)."""
    return _opened("CANCEL_SURVEY_REQUIRED")


def cancel_survey_comment_required() -> bool:
    """``CANCEL_SURVEY_COMMENT_REQUIRED`` as a bool (see :data:`_TRUTHY`)."""
    return _opened("CANCEL_SURVEY_COMMENT_REQUIRED")


def hold_default_ttl_seconds() -> int:
    """``HOLD_DEFAULT_TTL_SECONDS`` as a non-negative int (0 = never sweep).

    Env vars arrive as text, so the value is coerced here rather than at the
    call site; anything unparseable falls back to the default instead of
    crashing a charge path, and says so.
    """
    value = billing_settings.HOLD_DEFAULT_TTL_SECONDS
    if value is None:
        return 0
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        import logging

        logging.getLogger(__name__).error(
            "STAPEL_BILLING['HOLD_DEFAULT_TTL_SECONDS']=%r is not a number — "
            "falling back to %s seconds.",
            value,
            DEFAULTS["HOLD_DEFAULT_TTL_SECONDS"],
        )
        return DEFAULTS["HOLD_DEFAULT_TTL_SECONDS"]
    return max(seconds, 0)


CANCEL_AT_PERIOD_END = "period_end"
CANCEL_IMMEDIATELY = "immediate"
CANCEL_TIMINGS = (CANCEL_AT_PERIOD_END, CANCEL_IMMEDIATELY)


def subscription_cancel_timing(key: str) -> str:
    """``CLOSURE_`` / ``ERASURE_SUBSCRIPTION_CANCEL``: one of :data:`CANCEL_TIMINGS`."""
    value = str(getattr(billing_settings, key) or "").strip().lower()
    return value if value in CANCEL_TIMINGS else DEFAULTS[key]


def strict_checkout_reconciliation() -> bool:
    """``STRICT_CHECKOUT_RECONCILIATION`` as a bool (see :data:`_FALSY`)."""
    return _closed_unless_denied("STRICT_CHECKOUT_RECONCILIATION")


def legacy_idempotency_json_lookup() -> bool:
    """``LEGACY_IDEMPOTENCY_JSON_LOOKUP`` as a bool (see :data:`_FALSY`).

    Default-on: switching it off before the backfill turns every
    pre-0.11.0 retry key into a fresh charge, so only an explicit "no"
    closes it.
    """
    return _closed_unless_denied("LEGACY_IDEMPOTENCY_JSON_LOOKUP")


def axis_on(key: str) -> bool:
    """Whether route axis *key* (one of :data:`SURFACE_AXES`) is on."""
    return bool(getattr(billing_settings, key))


def reference_payments_on() -> bool:
    """``BILLING_REFERENCE_PAYMENTS``: the reference-payment surface is served."""
    return axis_on("BILLING_REFERENCE_PAYMENTS")


__all__ = [
    "SURFACE_AXES",
    "axis_on",
    "reference_payments_on",
    "billing_settings",
    "allow_unconfigured_payment_provider",
    "cancel_survey_comment_required",
    "cancel_survey_on",
    "cancel_survey_required",
    "credit_purchases_disabled",
    "hold_default_ttl_seconds",
    "legacy_idempotency_json_lookup",
    "allow_unknown_entitlement_keys",
    "allow_unknown_plan_slugs",
    "allow_unvalidated_redirect_urls",
    "strict_checkout_reconciliation",
    "subscription_cancel_timing",
]


def merge_forfeit_lot_sources() -> list[str]:
    """``MERGE_FORFEIT_LOT_SOURCES`` as a list of lot-source strings.

    A comma-separated env value is accepted; ``None`` means none.
    """
    value = billing_settings.MERGE_FORFEIT_LOT_SOURCES
    if value is None:
        return []
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    return [str(part) for part in value]
