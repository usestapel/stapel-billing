"""Django system checks for stapel-billing configuration.

Policy (docs/library-standard.md §3.7): E-level for configuration the
service cannot run with. A plan's ``entitlements`` map decides who may use
paid features; a key nobody recognises in there is a typo that silently
changes a paywall, and the honest moment to find it is deploy, not the
first customer support ticket.
"""
from django.core import checks


@checks.register(checks.Tags.compatibility)
def check_plan_entitlement_keys(app_configs, **kwargs):
    """E: every entitlement key a configured plan mentions must be declared."""
    from .catalog import PLANS
    from .conf import allow_unknown_entitlement_keys
    from .entitlements import declared_keys

    if allow_unknown_entitlement_keys():
        # The hatch silences the typo hunt below, so it must speak for
        # itself — its redirect sibling has said so on every boot since
        # BILL-02 (W102), while this one, which decides who gets paid
        # features, used to return quietly. A hatch turned on "for a week"
        # is found by `manage.py check`, not by an audit a year later.
        return [checks.Warning(
            "STAPEL_BILLING['ALLOW_UNKNOWN_ENTITLEMENT_KEYS'] is on: an "
            "entitlement key outside this deployment's vocabulary is "
            "ALLOWED instead of denied, so a typo or a stale caller reads "
            "as an unrestricted feature and no plan check stands between a "
            "user and a paid capability.",
            id="stapel_billing.W101",
        )]
    known = declared_keys()
    errors = []
    for plan in PLANS:
        for key in sorted((plan.entitlements or {})):
            if key in known:
                continue
            errors.append(checks.Error(
                f"STAPEL_BILLING['PLANS'] plan {plan.slug!r} declares the "
                f"entitlement key {key!r}, which is not part of this "
                "deployment's vocabulary. Add it to "
                "STAPEL_BILLING['ENTITLEMENT_KEYS'] if it is real — "
                "otherwise it is a typo and the feature it names is denied "
                "at runtime.",
                id="stapel_billing.E101",
            ))
    return errors


@checks.register(checks.Tags.compatibility)
def check_default_plan_slug(app_configs, **kwargs):
    """E: the plan every user falls back to must exist in the catalogue.

    ``Subscription.plan``'s field default is what a user without a
    subscription row — most users of a fresh deployment — is billed and
    gated as. A host whose ladder is starter/growth/scale never has a
    ``"free"`` entry, so that fallback resolves to nothing at all; the
    entitlement answer for it is now a deny, which is safe but denies
    *everyone*. This check makes that a deploy-time refusal instead.
    """
    from .catalog import get_plan
    from .conf import allow_unknown_plan_slugs
    from .models import Subscription

    if allow_unknown_plan_slugs():
        return []
    slug = Subscription._meta.get_field("plan").get_default()
    if get_plan(slug) is not None:
        return []
    return [checks.Error(
        f"The default subscription plan {slug!r} is not in "
        "STAPEL_BILLING['PLANS'], so every user without a subscription row "
        "resolves to a plan this deployment cannot describe. Add the slug to "
        "the plan catalogue (or change the model default in a host migration).",
        id="stapel_billing.E102",
    )]


@checks.register(checks.Tags.compatibility)
def check_payment_provider_configured(app_configs, **kwargs):
    """E: the payment seam must resolve *and* hold credentials.

    An unconfigured provider used to answer with dev placeholders — a 200
    carrying a fabricated checkout session, a portal link to nowhere, a
    cancel that cancelled nothing. It refuses now, which is right at runtime
    but late: the honest moment to learn that this deployment cannot take
    money is the deploy.

    ``PAYMENT_PROVIDER = None`` is the explicit "this host sells no
    credits" state: nothing is configured because nothing is sold, and the
    credit-purchase endpoints refuse (501). Nothing to check.
    """
    from .conf import allow_unconfigured_payment_provider, billing_settings
    from .providers.base import PaymentProvider

    try:
        cls = billing_settings.PAYMENT_PROVIDER
    except Exception as exc:
        return [checks.Error(
            f"STAPEL_BILLING['PAYMENT_PROVIDER'] could not be imported: {exc}",
            id="stapel_billing.E103",
        )]
    if cls is None:
        return []
    if not (isinstance(cls, type) and issubclass(cls, PaymentProvider)):
        return [checks.Error(
            "STAPEL_BILLING['PAYMENT_PROVIDER'] must be a PaymentProvider "
            f"subclass, got {cls!r}.",
            id="stapel_billing.E103",
        )]
    if allow_unconfigured_payment_provider():
        return [checks.Warning(
            "STAPEL_BILLING['ALLOW_UNCONFIGURED_PAYMENT_PROVIDER'] is on: an "
            "unconfigured payment provider answers with dev placeholders, so "
            "checkout returns a fabricated session id, the portal link goes "
            "nowhere and a cancelled subscription is only cancelled locally. "
            "Never right outside a developer's machine.",
            id="stapel_billing.W104",
        )]
    try:
        configured = cls().is_configured()
    except Exception as exc:
        return [checks.Error(
            f"STAPEL_BILLING['PAYMENT_PROVIDER'] {cls.__name__} could not "
            f"report whether it is configured: {exc}",
            id="stapel_billing.E104",
        )]
    if configured:
        return []
    return [checks.Error(
        f"The payment provider {cls.__name__} is not configured (the default "
        "Stripe provider needs STAPEL_BILLING['STRIPE_SECRET_KEY'] and the "
        "stripe SDK), so every checkout, portal and cancel request fails. "
        "Configure it. A deployment that sells no credits sets "
        "STAPEL_BILLING['PAYMENT_PROVIDER'] = None; a developer's machine may "
        "set STAPEL_BILLING['ALLOW_UNCONFIGURED_PAYMENT_PROVIDER'] to accept "
        "dev placeholders instead.",
        id="stapel_billing.E104",
    )]


@checks.register(checks.Tags.security)
def check_redirect_allowlist(app_configs, **kwargs):
    """W: the open-redirect guard is only as good as the origins it knows."""
    from .conf import allow_unvalidated_redirect_urls
    from .redirects import allowed_origins

    if allow_unvalidated_redirect_urls():
        return [checks.Warning(
            "STAPEL_BILLING['ALLOW_UNVALIDATED_REDIRECT_URLS'] is on: a "
            "request-supplied checkout/portal redirect URL is forwarded to "
            "the payment provider unchecked, which makes the billing "
            "endpoints an authenticated open redirect.",
            id="stapel_billing.W102",
        )]
    if not allowed_origins():
        return [checks.Warning(
            "No redirect origin is configured, so every request-supplied "
            "checkout/portal redirect URL is rejected. Set "
            "STAPEL_BILLING['REDIRECT_ALLOWED_ORIGINS'], one of the "
            "CHECKOUT_*/PORTAL_RETURN_URL fallbacks, or FRONTEND_URL.",
            id="stapel_billing.W103",
        )]
    return []


@checks.register(checks.Tags.compatibility)
def check_expiry_is_scheduled(app_configs, **kwargs):
    """W105: credits are sold with an expiry and nothing enforces it.

    Subscription bundles are granted with a deadline (`CreditLot.expires_at`
    = the period end the customer paid for). The deadline is only a fact if
    something acts on it: without ``expire_credit_lots`` the credits stay
    spendable forever, so a cancelled subscriber keeps the last month's
    bundle and the plan ladder quietly stops being a ladder. The same
    schedule carries ``expire_holds``, whose absence leaves the credits of
    any pipeline that crashed mid-charge reserved for good.

    Only hosts that drive a beat schedule are checked: a host with no
    ``CELERY_BEAT_SCHEDULE`` runs the plain callables in ``tasks.py`` from
    its own cron, which this process cannot see and must not second-guess.
    """
    from django.conf import settings

    from .tasks import (
        EXPIRE_HOLDS_TASK_NAME,
        EXPIRE_LOTS_TASK_NAME,
        RECONCILE_TASK_NAME,
    )

    schedule = getattr(settings, "CELERY_BEAT_SCHEDULE", None)
    if not schedule:
        return []
    scheduled = {(entry or {}).get("task") for entry in schedule.values()}
    missing = [
        name
        for name in (EXPIRE_LOTS_TASK_NAME, EXPIRE_HOLDS_TASK_NAME, RECONCILE_TASK_NAME)
        if name not in scheduled
    ]
    if not missing:
        return []
    return [checks.Warning(
        "CELERY_BEAT_SCHEDULE has no entry for " + ", ".join(missing) + ": "
        "credits granted with an expiry never actually expire, abandoned "
        "credit holds stay reserved forever, and nothing checks the wallet "
        "balance cache against the lots it summarises.",
        hint=(
            "CELERY_BEAT_SCHEDULE = {**get_billing_beat_schedule(), ...} "
            "(stapel_billing.tasks), or run stapel_billing.tasks."
            "expire_credit_lots / expire_holds / reconcile_wallets from your "
            "own scheduler."
        ),
        id="stapel_billing.W105",
    )]


@checks.register(checks.Tags.compatibility)
def check_plan_bundle_grants_are_scheduled(app_configs, **kwargs):
    """W106: a plan bundles credits that nothing hands over.

    Credits used to enter a wallet only through a Stripe webhook, so a plan
    whose bundle is not sold through Stripe granted nothing at all — its
    ``monthly_credits_included`` was a number in a catalogue that no code
    path read, and the customers on it started and stayed at zero. 0.11.0
    adds the worker that grants it; a deployment that configures the
    catalogue and not the worker is back in the old state, and the honest
    moment to learn that is deploy.

    Narrow on purpose. It fires only when the plan every user without a
    subscription row falls back to bundles credits — the free-tier case
    this exists for — and only for hosts that drive a beat schedule (a host
    on its own cron runs callables this process cannot see, and must not be
    second-guessed).
    """
    from django.conf import settings

    from .catalog import get_plan
    from .models import Subscription
    from .tasks import GRANT_PLAN_BUNDLES_TASK_NAME

    schedule = getattr(settings, "CELERY_BEAT_SCHEDULE", None)
    if not schedule:
        return []
    scheduled = {(entry or {}).get("task") for entry in schedule.values()}
    if GRANT_PLAN_BUNDLES_TASK_NAME in scheduled:
        return []
    slug = Subscription._meta.get_field("plan").get_default()
    entry = get_plan(slug)
    if entry is None or entry.monthly_credits_included <= 0:
        return []
    return [checks.Warning(
        f"The default plan {slug!r} bundles {entry.monthly_credits_included} "
        "credit(s) per period, but CELERY_BEAT_SCHEDULE has no entry for "
        f"{GRANT_PLAN_BUNDLES_TASK_NAME}: nothing grants them. Every other "
        "grant path in this module runs off a Stripe webhook, and a free "
        "tier has no Stripe subscription — so those users sit at a zero "
        "balance while the catalogue advertises credits.",
        hint=(
            "CELERY_BEAT_SCHEDULE = {**get_billing_beat_schedule(), ...} "
            "(stapel_billing.tasks), run stapel_billing.tasks."
            "grant_plan_bundles from your own scheduler, or call "
            "stapel_billing.services.grant_plan_bundle where your host "
            "assigns the plan."
        ),
        id="stapel_billing.W106",
    )]


@checks.register(checks.Tags.compatibility)
def check_stripe_webhook_handlers(app_configs, **kwargs):
    """E106: every registered Stripe webhook handler must resolve.

    The registry is the seam that replaced the view's if/elif chain, so a
    typo in it is not a typo in a log line — it is a payment event that
    arrives, matches an entry, and cannot be run. Stripe retries, the retry
    fails the same way, and the customer's checkout is never credited. The
    honest moment to find a dotted path that does not import is deploy.
    """
    from django.core.exceptions import ImproperlyConfigured

    from .conf import billing_settings
    from .webhooks import _resolve

    errors = []
    for event_type, value in (billing_settings.STRIPE_WEBHOOK_HANDLERS or {}).items():
        try:
            handler = _resolve(value)
        except ImproperlyConfigured as exc:
            errors.append(checks.Error(
                str(exc),
                hint=f"STAPEL_BILLING['STRIPE_WEBHOOK_HANDLERS']['{event_type}']",
                id="stapel_billing.E106",
            ))
            continue
        if handler is not None and not callable(handler):
            errors.append(checks.Error(
                f"STAPEL_BILLING['STRIPE_WEBHOOK_HANDLERS']['{event_type}'] "
                f"resolves to {handler!r}, which is not callable.",
                id="stapel_billing.E106",
            ))
    return errors


@checks.register(checks.Tags.compatibility)
def check_reference_payments(app_configs, **kwargs):
    """E107/W107, W108, E109 — reference payments are configured coherently.

    * E107 (W107 in the prototype posture stage): a merchant in ``MERCHANTS``
      uses the mock provider — every payment for that scope is fake money.
      Outside the prototype stage the mock refuses at runtime too; this
      says so at deploy. A custom ``MERCHANT_RESOLVER`` cannot be
      introspected: the runtime refusal is the only guard there.
    * W108: reference types are declared and a beat-driven host has no
      entry for ``poll_payments`` — a lost callback is then never found.
    * E109: a reference type with no quote, or a merchant naming a provider
      nobody registered or one that takes no reference payments, or one whose
      ``desk_ref`` is not a string of at most 64 characters.
    """
    from django.conf import settings

    from collections.abc import Mapping

    from .conf import billing_settings
    from .merchants import merchant_from_mapping
    from .payments import provider_names
    from .providers.registry import supports_reference_payments
    from .tasks import POLL_PAYMENTS_TASK_NAME

    findings = []
    known = set(provider_names())
    for scope, raw in (billing_settings.MERCHANTS or {}).items():
        if isinstance(raw, Mapping):
            try:
                merchant_from_mapping(raw)
            except ValueError as exc:
                findings.append(checks.Error(
                    f"STAPEL_BILLING['MERCHANTS'][{scope!r}]: {exc}.",
                    id="stapel_billing.E109",
                ))
        provider = str(getattr(raw, "provider", None) or (raw or {}).get("provider") or "")
        if provider not in known:
            findings.append(checks.Error(
                f"STAPEL_BILLING['MERCHANTS'][{scope!r}] names provider {provider!r}, "
                f"which is not registered ({', '.join(sorted(known))}).",
                id="stapel_billing.E109",
            ))
        elif not supports_reference_payments(provider):
            findings.append(checks.Error(
                f"STAPEL_BILLING['MERCHANTS'][{scope!r}] names provider {provider!r}, "
                "which takes no reference payments.",
                hint="Name a provider adapter that implements create_payment "
                     "(reference_payments = True).",
                id="stapel_billing.E109",
            ))
        if provider == "mock":
            from stapel_core.django.presets import stage_finding

            finding = checks.Error(
                f"STAPEL_BILLING['MERCHANTS'][{scope!r}] uses the mock payment "
                "provider: payments for that scope move no money.",
                hint="Configure a real provider for the scope; the mock is for "
                     "a prototype posture only.",
                id="stapel_billing.E107",
            )
            findings.append(stage_finding(finding, warning_id="stapel_billing.W107"))
    types = billing_settings.REFERENCE_TYPES or {}
    for name, spec in types.items():
        if spec is None:
            continue
        if not (spec or {}).get("quote_function") and not (spec or {}).get("quote_callable"):
            findings.append(checks.Error(
                f"STAPEL_BILLING['REFERENCE_TYPES'][{name!r}] declares no "
                "quote_function / quote_callable: nothing can price it.",
                id="stapel_billing.E109",
            ))
    schedule = getattr(settings, "CELERY_BEAT_SCHEDULE", None)
    if types and schedule:
        scheduled = {(entry or {}).get("task") for entry in schedule.values()}
        if POLL_PAYMENTS_TASK_NAME not in scheduled:
            findings.append(checks.Warning(
                f"CELERY_BEAT_SCHEDULE has no entry for {POLL_PAYMENTS_TASK_NAME}: "
                "a payment whose provider callback is lost stays pending forever.",
                hint="CELERY_BEAT_SCHEDULE = {**get_billing_beat_schedule(), ...}, "
                     "or run stapel_billing.tasks.poll_payments every minute from cron.",
                id="stapel_billing.W108",
            ))
    return findings
