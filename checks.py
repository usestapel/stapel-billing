"""Django system checks for stapel-billing configuration.

Policy (docs/library-standard.md §3.7): E-level for configuration the
service cannot run with. A plan's ``entitlements`` map decides who may use
paid features; a key nobody recognises in there is a typo that silently
changes a paywall, and the honest moment to find it is deploy, not the
first customer support ticket.
"""
import logging

from django.core import checks

logger = logging.getLogger(__name__)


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
    """E107/W107, E109 — reference payments are configured coherently.

    * E107 (W107 in the prototype posture stage): a merchant in ``MERCHANTS``
      uses the mock provider — every payment for that scope is fake money.
      Outside the prototype stage the mock refuses at runtime too; this
      says so at deploy. A custom ``MERCHANT_RESOLVER`` cannot be
      introspected: the runtime refusal is the only guard there.
    * E109: a reference type with no quote, or a merchant naming a provider
      nobody registered or one that takes no reference payments, or one whose
      ``desk_ref`` is not a string of at most 64 characters.

    The poll's schedule is checked with the route axis (E112).
    """
    from collections.abc import Mapping

    from .conf import billing_settings
    from .merchants import merchant_from_mapping
    from .payments import provider_names
    from .providers.registry import supports_reference_payments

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
    return findings


#: Settings that only ever act behind the reference-payment surface.
_REFERENCE_PAYMENT_SETTINGS = (
    "MERCHANTS", "MERCHANT_RESOLVER", "REFERENCE_TYPES", "REFERENCE_PROVIDERS",
)

_TURN_ON_REFERENCE_PAYMENTS = 'STAPEL_BILLING["BILLING_REFERENCE_PAYMENTS"] = True'


def _set_by_host(key: str) -> bool:
    """*key* comes from the host (the namespace dict or a flat setting) with a
    value that configures something. All four keys are ``no_env``."""
    from django.conf import settings

    from .conf import DEFAULTS

    namespace = getattr(settings, "STAPEL_BILLING", None) or {}
    if key in namespace:
        value = namespace[key]
    elif hasattr(settings, key):
        value = getattr(settings, key)
    else:
        return False
    return bool(value) and value != DEFAULTS[key]


def reference_settings_without_axis() -> list[str]:
    """The E110 condition: the reference-payment settings the host
    configured while ``BILLING_REFERENCE_PAYMENTS`` is off."""
    from .conf import reference_payments_on

    if reference_payments_on():
        return []
    return [key for key in _REFERENCE_PAYMENT_SETTINGS if _set_by_host(key)]


def _e110_message(configured) -> str:
    return (", ".join(f"STAPEL_BILLING[{k!r}]" for k in configured)
            + " configured, but STAPEL_BILLING['BILLING_REFERENCE_PAYMENTS'] "
            "is off: the payments/... routes, the provider callbacks and the "
            "poll are not served, so no reference payment can be taken or "
            "finished.")


_E110_HINT = (f"Set {_TURN_ON_REFERENCE_PAYMENTS} (off by default since 0.29.0), "
              "or remove the settings named above.")


def log_boot_errors() -> None:
    """Log the E110 condition at ERROR when a process starts.

    System checks run on ``manage.py`` commands (``check``, ``migrate``,
    ``runserver``), not when gunicorn, uvicorn or a celery worker imports
    the project, so a host that deploys without them would never see E110.
    Called from ``AppConfig.ready()``; never raises.
    """
    try:
        configured = reference_settings_without_axis()
    except Exception:  # noqa: BLE001 — a log line must never fail the boot
        logger.exception("stapel_billing: could not evaluate the route axes")
        return
    if configured:
        logger.error("stapel_billing.E110: %s %s", _e110_message(configured), _E110_HINT)


@checks.register(checks.Tags.compatibility)
def check_route_axes(app_configs, **kwargs):
    """Combinations of the ``BILLING_*`` route axes that cannot work.

    E110  MERCHANTS, MERCHANT_RESOLVER, REFERENCE_TYPES or REFERENCE_PROVIDERS
          is configured while BILLING_REFERENCE_PAYMENTS is off: the host
          means to take reference payments, and nothing serves them (no
          route, no callback, no poll).
    E111  BILLING_CREDIT_PURCHASES on, BILLING_CREDITS off: a purchase would
          credit a wallet nobody can see.
    E112  BILLING_REFERENCE_PAYMENTS on and a beat-driven host has no entry
          for poll_payments: a payment whose callback is lost is never
          measured again.

    E112 looks only at hosts that drive a ``CELERY_BEAT_SCHEDULE`` setting; a
    host without one runs the plain callables from its own scheduler, or
    keeps its schedule in the database (django-celery-beat's
    ``DatabaseScheduler``), which nothing here can see. A poll entry with the
    axis off is not a finding: the schedule factory includes it by default
    and the task does nothing then.
    """
    from django.conf import settings

    from .conf import axis_on, reference_payments_on
    from .tasks import POLL_PAYMENTS_TASK_NAME

    found = []
    reference = reference_payments_on()
    configured = reference_settings_without_axis()
    if configured:
        found.append(checks.Error(_e110_message(configured), hint=_E110_HINT,
                                  id="stapel_billing.E110"))
    if axis_on("BILLING_CREDIT_PURCHASES") and not axis_on("BILLING_CREDITS"):
        found.append(checks.Error(
            "STAPEL_BILLING['BILLING_CREDIT_PURCHASES'] is on but "
            "STAPEL_BILLING['BILLING_CREDITS'] is off: a purchase would credit "
            "a wallet this deployment does not serve.",
            hint="Turn BILLING_CREDITS on, or turn BILLING_CREDIT_PURCHASES off.",
            id="stapel_billing.E111",
        ))
    schedule = getattr(settings, "CELERY_BEAT_SCHEDULE", None)
    if schedule:
        scheduled = POLL_PAYMENTS_TASK_NAME in {
            (entry or {}).get("task") for entry in schedule.values()
        }
        if reference and not scheduled:
            found.append(checks.Error(
                f"STAPEL_BILLING['BILLING_REFERENCE_PAYMENTS'] is on but "
                f"CELERY_BEAT_SCHEDULE has no entry for {POLL_PAYMENTS_TASK_NAME}: "
                "a payment whose provider callback is lost stays pending forever.",
                hint="CELERY_BEAT_SCHEDULE = {**get_billing_beat_schedule(), "
                     "...} without reference_payments=False, or run "
                     "stapel_billing.tasks.poll_payments every minute from cron "
                     "and drop it from the beat schedule.",
                id="stapel_billing.E112",
            ))
    return found


@checks.register(checks.Tags.compatibility)
def check_cancel_survey(app_configs, **kwargs):
    """E117: the ``CANCEL_SURVEY*`` settings do not describe a survey."""
    from .cancellation import config_problems

    return [
        checks.Error(
            problem,
            hint="See \"Cancellation survey\" in stapel-billing's MODULE.md.",
            id="stapel_billing.E117",
        )
        for problem in config_problems()
    ]


@checks.register(checks.Tags.compatibility)
def check_plan_checkouts_are_settled(app_configs, **kwargs):
    """W113: plans are sold and nothing retries a duplicate's cancel.

    A duplicate subscription is cancelled right after the commit that
    records it; when that call fails or never runs, only
    ``settle_plan_checkouts`` cancels it before its next renewal. Fires for
    hosts that drive a ``CELERY_BEAT_SCHEDULE``, sell through a configured
    provider and have no entry for it.
    """
    from django.conf import settings

    from .tasks import SETTLE_PLAN_CHECKOUTS_TASK_NAME, _plans_are_sold

    schedule = getattr(settings, "CELERY_BEAT_SCHEDULE", None)
    if not schedule or not _plans_are_sold():
        return []
    if SETTLE_PLAN_CHECKOUTS_TASK_NAME in {
        (entry or {}).get("task") for entry in schedule.values()
    }:
        return []
    return [checks.Warning(
        f"CELERY_BEAT_SCHEDULE has no entry for {SETTLE_PLAN_CHECKOUTS_TASK_NAME}: "
        "a duplicate subscription whose cancel failed keeps renewing until "
        "someone cancels it by hand.",
        hint=(
            "CELERY_BEAT_SCHEDULE = {**get_billing_beat_schedule(), ...} "
            "(stapel_billing.tasks), or run stapel_billing.tasks."
            "settle_plan_checkouts hourly from your own scheduler."
        ),
        id="stapel_billing.W113",
    )]


@checks.register(checks.Tags.compatibility)
def check_closure_cancel_settings(app_configs, **kwargs):
    """E116: an unknown timing for the cancel of a closing account's subscription."""
    from .conf import CANCEL_TIMINGS, DEFAULTS, billing_settings

    return [
        checks.Error(
            f"STAPEL_BILLING['{key}'] is {getattr(billing_settings, key)!r}: "
            f"expected one of {', '.join(map(repr, CANCEL_TIMINGS))}. "
            f"{DEFAULTS[key]!r} is used.",
            id="stapel_billing.E116",
        )
        for key in ("CLOSURE_SUBSCRIPTION_CANCEL", "ERASURE_SUBSCRIPTION_CANCEL")
        if str(getattr(billing_settings, key) or "").strip().lower() not in CANCEL_TIMINGS
    ]


@checks.register(checks.Tags.compatibility)
def check_requested_notification_types(app_configs, **kwargs):
    """W114: stapel-notifications here does not register a type billing requests.

    It would accept the request on the bus and drop it. The bundled
    subscriber takes no send-once claim for such a type, so the letter stays
    owed until the type is registered. Silent when stapel-notifications is
    not importable in this process: it may run as another service, and this
    check cannot see that one.
    """
    from .notifications import types_not_registered_here

    missing = types_not_registered_here()
    if not missing:
        return []
    return [checks.Warning(
        f"stapel-notifications in this process does not register "
        f"{', '.join(missing)}: stapel-billing requests it and no letter is "
        "delivered.",
        hint=(
            "Upgrade stapel-notifications to a release that registers it (or "
            "register it with a template in STAPEL_NOTIFICATIONS['TYPES']), "
            "then run manage.py billing_request_duplicate_notices. This check "
            "cannot see a stapel-notifications that runs in another service."
        ),
        id="stapel_billing.W114",
    )]


@checks.register(checks.Tags.compatibility)
def check_plan_exits(app_configs, **kwargs):
    """W115: plans are sold and no return URL for the customer portal is set.

    A refused plan checkout (``payment_past_due``) offers the portal to pay
    the open invoice. Without ``PORTAL_RETURN_URL`` or ``FRONTEND_URL`` the
    portal opens only when the client sends its own ``return_url``. This
    check cannot see whether the provider account has its portal configured
    (the portal then answers 502); ``POST subscription/cancel`` stays an
    exit either way.
    """
    from .catalog import get_plans
    from .conf import axis_on, billing_settings, credit_purchases_disabled
    from .redirects import frontend_url

    if credit_purchases_disabled() or not axis_on("BILLING_CREDIT_PURCHASES"):
        return []
    if not any(plan.price_cents > 0 for plan in get_plans()):
        return []
    if billing_settings.PORTAL_RETURN_URL or frontend_url():
        return []
    return [checks.Warning(
        "Plans are sold and neither STAPEL_BILLING['PORTAL_RETURN_URL'] nor "
        "FRONTEND_URL is set: GET portal works only when the client sends "
        "return_url, so a customer refused with payment_past_due may have "
        "no way to the provider's portal.",
        hint=(
            "Set PORTAL_RETURN_URL (or FRONTEND_URL). This check cannot see "
            "whether the provider account has its customer portal configured; "
            "check that in the provider's dashboard."
        ),
        id="stapel_billing.W115",
    )]


@checks.register(checks.Tags.database)
def check_duplicate_subscription_reviews(app_configs, databases=None, **kwargs):
    """W112: duplicate subscriptions recorded and not yet resolved by a person.

    Each needs a person: the overlap is refunded by hand, then
    ``services.resolve_duplicate_subscription`` closes it. Runs where Django
    runs database checks (``migrate``, ``check --database <alias>``), not
    when a web or worker process starts; an absent table is not a finding.
    """
    from django.db import DatabaseError, router

    from .models import ProviderGrant

    found = []
    for alias in databases or ():
        if not router.allow_migrate_model(alias, ProviderGrant):
            continue
        grants = ProviderGrant.objects.using(alias).filter(
            provider=ProviderGrant.PROVIDER_LOCAL
        )
        open_reviews = grants.filter(
            scope=ProviderGrant.SCOPE_DUPLICATE_SUBSCRIPTION
        ).exclude(
            external_id__in=grants.filter(
                scope=ProviderGrant.SCOPE_DUPLICATE_SUBSCRIPTION_RESOLVED
            ).values("external_id")
        )
        try:
            if not open_reviews.exists():
                continue
            count = _bounded_count(open_reviews)
        except DatabaseError:
            continue
        found.append(checks.Warning(
            f"Database '{alias}' has {count} duplicate subscription(s) recorded "
            "and not resolved: a customer was charged twice in parallel and the "
            "overlap has not been confirmed as refunded.",
            hint=(
                "manage.py billing_report_duplicate_subscriptions lists them; "
                "refund the overlap, then call stapel_billing.services."
                "resolve_duplicate_subscription(<id>, actor=..., note=...)."
            ),
            id="stapel_billing.W112",
        ))
    return found


#: A dormant-data count stops here and reports "at least".
DORMANT_COUNT_CAP = 1000


def _bounded_count(queryset) -> str:
    n = queryset[: DORMANT_COUNT_CAP + 1].count()
    return f"at least {DORMANT_COUNT_CAP}" if n > DORMANT_COUNT_CAP else str(n)


@checks.register(checks.Tags.database)
def check_dormant_reference_payments(app_configs, databases=None, **kwargs):
    """W110: open reference payments or refunds while the axis is off.

    Runs where Django runs database checks (``migrate``, ``check
    --database <alias>``). Nothing answers their callbacks while the routes
    are not mounted, and a payer cannot follow them. An axis that is on costs
    no query; an absent table (before the first migrate) is not a finding.
    """
    from django.db import DatabaseError, router

    from .conf import reference_payments_on
    from .models import Payment, PaymentRefund, PaymentStatus, RefundStatus

    if reference_payments_on():
        return []
    found = []
    for alias in databases or ():
        if not router.allow_migrate_model(alias, Payment):
            continue
        try:
            dormant = [
                (_bounded_count(qs), what)
                for qs, what in (
                    (Payment.objects.using(alias).filter(
                        status__in=(PaymentStatus.CREATED, PaymentStatus.PENDING)),
                     "open reference payment(s)"),
                    (PaymentRefund.objects.using(alias).filter(
                        status=RefundStatus.PENDING),
                     "pending refund(s)"),
                )
                if qs.exists()
            ]
        except DatabaseError:
            continue
        for count, what in dormant:
            found.append(checks.Warning(
                "STAPEL_BILLING['BILLING_REFERENCE_PAYMENTS'] is off and "
                f"database '{alias}' has {count} {what}: their provider "
                "callbacks and the payer's routes are not served. The rows are "
                "kept, not changed.",
                hint=f"Set {_TURN_ON_REFERENCE_PAYMENTS} until they are settled.",
                id="stapel_billing.W110",
            ))
    return found


@checks.register(checks.Tags.database)
def check_refunds_stopped_by_an_older_release(app_configs, databases=None, **kwargs):
    """W111: pending refunds an older release stopped polling.

    0.28.0 and earlier stopped a pending refund at its give-up horizon with
    ``last_error = "poll_stopped"`` and told nobody. Billing does not poll
    such a refund again; the next poll run flags its payment
    ``poll_gave_up``. Until the refund is final this check counts them, with
    the axis on or off. Runs where Django runs database checks
    (``migrate``, ``check --database <alias>``); an absent table is not a
    finding.
    """
    from django.db import DatabaseError, router

    from .models import PaymentRefund, RefundStatus
    from .payments import REFUND_POLL_STOPPED

    found = []
    for alias in databases or ():
        if not router.allow_migrate_model(alias, PaymentRefund):
            continue
        stopped = PaymentRefund.objects.using(alias).filter(
            status=RefundStatus.PENDING, last_error=REFUND_POLL_STOPPED)
        try:
            if not stopped.exists():
                continue
            count = _bounded_count(stopped)
            measurable = stopped.exclude(provider_ref="")
            blind = stopped.filter(provider_ref="")
            hints = []
            if measurable.exists():
                hints.append(
                    f"{_bounded_count(measurable)} with a provider object: close each "
                    "with stapel_billing.payments.close_stuck_refund (measured first) or "
                    "wait for its provider callback.")
            if blind.exists():
                hints.append(
                    f"{_bounded_count(blind)} without a provider object (the create never "
                    "answered): nothing can measure them; check each at the provider, and "
                    "if it paid nothing out record that with "
                    "stapel_billing.payments.record_refund_outcome(outcome='failed'). A "
                    "payout is never recorded without its provider object: one the provider "
                    "did pay out stays pending, its payment in review.")
        except DatabaseError:
            continue
        found.append(checks.Warning(
            f"Database '{alias}' has {count} pending refund(s) an older release "
            "stopped polling (last_error 'poll_stopped'): nothing measures them "
            "and their money may or may not have gone back.",
            hint=" ".join(hints),
            id="stapel_billing.W111",
        ))
    return found
