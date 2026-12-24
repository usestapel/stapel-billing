"""A block the configuration did not open is not mounted.

Each ``BILLING_*`` route axis gates one block of the URLconf. Off: the routes
answer 404 and their operations are absent from the OpenAPI schema generated
for that configuration. On: both are there. Each test rebuilds the URLconf
under a configuration; the suite's own mount runs with the whole surface on
(``_codegen_settings.FULL_SURFACE``), so these tests are the ones that read
the shipped defaults.
"""
import importlib
import json
import subprocess
import sys
import types
import uuid
from pathlib import Path

import pytest
from django.test import override_settings
from django.urls import Resolver404, clear_url_caches, include, path, resolve

from stapel_billing import urls as billing_urls
from stapel_billing import urls_v1

MOUNT = "/billing/api/v1/"
SCHEMA = "/billing/api/v1/"
PAYMENT = str(uuid.uuid4())

#: axis -> (sample routes relative to v1/, schema paths).
AXES = {
    "BILLING_CREDITS": (
        ["wallet", "wallet/transactions"],
        {SCHEMA + "wallet", SCHEMA + "wallet/transactions"},
    ),
    "BILLING_CREDIT_PURCHASES": (
        ["checkout", "checkout/simulate"],
        {SCHEMA + "checkout", SCHEMA + "checkout/simulate"},
    ),
    "BILLING_STRIPE_WEBHOOK": (
        ["webhooks/stripe"],
        {SCHEMA + "webhooks/stripe"},
    ),
    "BILLING_INTERNAL_API": (
        ["internal/debit"],
        {SCHEMA + "internal/debit"},
    ),
    "BILLING_REFERENCE_PAYMENTS": (
        [
            "payments", "payments/options", "payments/quote", "payments/scope",
            f"payments/{PAYMENT}", f"payments/{PAYMENT}/refund",
            f"payments/{PAYMENT}/mock", "payments/callbacks/mock",
            "payments/mock/ref-1",
        ],
        {
            SCHEMA + "payments", SCHEMA + "payments/options",
            SCHEMA + "payments/quote", SCHEMA + "payments/scope",
            SCHEMA + "payments/{payment_id}", SCHEMA + "payments/{payment_id}/refund",
            SCHEMA + "payments/{payment_id}/mock",
            SCHEMA + "payments/callbacks/{provider}",
        },
    ),
}
ALL_OFF = {axis: False for axis in AXES}
ALL_ON = {axis: True for axis in AXES}
ALWAYS_ON = ["products", "portal", "subscription", "subscription/cancel",
             "error-keys/", "capabilities"]
ALWAYS_ON_SCHEMA = {
    SCHEMA + "products", SCHEMA + "portal", SCHEMA + "subscription",
    SCHEMA + "subscription/cancel", SCHEMA + "capabilities",
}

#: v0.28.0's URL patterns, in order (resolved from ``git archive v0.28.0``).
V0_28_ROUTES = [
    "wallet",
    "wallet/transactions",
    "products",
    "checkout",
    "checkout/simulate",
    "portal",
    "subscription",
    "subscription/cancel",
    "webhooks/stripe",
    "internal/debit",
    "payments",
    "payments/options",
    "payments/quote",
    "payments/scope",
    "payments/<uuid:payment_id>",
    "payments/<uuid:payment_id>/refund",
    "payments/<uuid:payment_id>/mock",
    "payments/callbacks/<slug:provider>",
    "payments/mock/<str:provider_ref>",
    "error-keys/",
]

#: The default surface: v0.28.0 without reference payments, plus capabilities.
DEFAULT_ROUTES = [
    r for r in V0_28_ROUTES if not r.startswith("payments")
] + ["capabilities"]


@pytest.fixture(autouse=True)
def _product_defaults_then_restore_full_surface():
    """Read what a deployment gets by default: put the shipped defaults back
    (the suite overlays open ones), and rebuild the suite's surface after."""
    from stapel_billing.conf import DEFAULTS, billing_settings

    saved = dict(billing_settings.defaults)
    billing_settings.defaults.clear()
    billing_settings.defaults.update(DEFAULTS)
    billing_settings.reload()
    yield
    billing_settings.defaults.clear()
    billing_settings.defaults.update(saved)
    billing_settings.reload()
    importlib.reload(urls_v1)
    importlib.reload(billing_urls)
    clear_url_caches()


def _urlconf_under(config):
    """The mounted URLconf as a deployment with this STAPEL_BILLING builds it."""
    from stapel_billing.conf import billing_settings

    with override_settings(STAPEL_BILLING=config):
        billing_settings.reload()
        importlib.reload(urls_v1)
        importlib.reload(billing_urls)
        module = types.ModuleType("_route_axes_urls")
        module.urlpatterns = [path("billing/api/", include(billing_urls))]
        module.inner = [str(p.pattern) for p in urls_v1.urlpatterns]
    billing_settings.reload()
    clear_url_caches()
    return module


def _resolves(urlconf, relative):
    try:
        resolve(f"{MOUNT}{relative}", urlconf=urlconf)
        return True
    except Resolver404:
        return False


def _key(config):
    return json.dumps(config, sort_keys=True)


#: Every configuration whose schema a test reads.
CONFIGS = (
    [{axis: False} for axis in AXES]
    + [{axis: True} for axis in AXES]
    + [{**ALL_OFF, axis: True} for axis in AXES]
    + [ALL_OFF, ALL_ON, {}]
)


@pytest.fixture(scope="module")
def schema_paths():
    """``{config: {path}}`` — the OpenAPI schema drf-spectacular generates
    over the URLconf rebuilt under each configuration, in one clean
    interpreter (tests/_schema_under_config.py)."""
    proc = subprocess.run(
        [sys.executable, str(Path(__file__).with_name("_schema_under_config.py"))],
        input=json.dumps(CONFIGS), capture_output=True, text=True,
        cwd=str(Path(__file__).resolve().parent.parent),
    )
    assert proc.returncode == 0, proc.stderr[-4000:]
    answers = json.loads(proc.stdout)
    assert len(answers) == len(CONFIGS)
    return {_key(c): {p for p, _ in ops} for c, ops in zip(CONFIGS, answers)}


@pytest.mark.parametrize("axis", list(AXES))
def test_axis_off_unmounts_its_routes_and_its_operations(axis, schema_paths):
    routes, operations = AXES[axis]
    urlconf = _urlconf_under({axis: False})
    assert [r for r in routes if _resolves(urlconf, r)] == []
    published = schema_paths[_key({axis: False})]
    assert operations & published == set()
    assert SCHEMA + "capabilities" in published
    assert all(_resolves(urlconf, r) for r in ALWAYS_ON)


@pytest.mark.parametrize("axis", list(AXES))
@pytest.mark.django_db
def test_axis_off_answers_404_over_http(axis, client, settings):
    """The client's path: a request to a switched-off route is a plain 404."""
    routes, _ = AXES[axis]
    module_name = f"_route_axes_http_{axis.lower()}"
    module = _urlconf_under({axis: False})
    sys.modules[module_name] = module
    try:
        settings.ROOT_URLCONF = module_name
        statuses = {r: client.post(f"{MOUNT}{r}").status_code for r in routes}
    finally:
        sys.modules.pop(module_name, None)
    assert set(statuses.values()) == {404}, statuses


@pytest.mark.parametrize("axis", list(AXES))
def test_axis_on_mounts_its_routes_and_its_operations(axis, schema_paths):
    routes, operations = AXES[axis]
    urlconf = _urlconf_under({axis: True})
    assert [r for r in routes if not _resolves(urlconf, r)] == []
    assert operations <= schema_paths[_key({axis: True})]


@pytest.mark.parametrize("axis", list(AXES))
def test_one_axis_opens_exactly_its_own_block(axis, schema_paths):
    urlconf = _urlconf_under({**ALL_OFF, axis: True})
    gated = {r for routes, _ in AXES.values() for r in routes}
    assert {r for r in gated if _resolves(urlconf, r)} == set(AXES[axis][0])
    published = schema_paths[_key({**ALL_OFF, axis: True})]
    assert published == ALWAYS_ON_SCHEMA | AXES[axis][1]


def test_with_every_axis_off_only_the_always_on_blocks_remain(schema_paths):
    urlconf = _urlconf_under(ALL_OFF)
    assert urlconf.inner == [
        "products", "portal", "subscription", "subscription/cancel",
        "error-keys/", "capabilities",
    ]
    assert schema_paths[_key(ALL_OFF)] == ALWAYS_ON_SCHEMA


def test_the_default_surface_is_0_28_without_reference_payments_plus_capabilities(
    schema_paths,
):
    urlconf = _urlconf_under({})
    assert urlconf.inner == DEFAULT_ROUTES
    assert schema_paths[_key({})] == (
        {SCHEMA + r for r in DEFAULT_ROUTES if r != "error-keys/"}
    )


def test_the_full_surface_is_0_28_plus_capabilities(schema_paths):
    urlconf = _urlconf_under(ALL_ON)
    assert urlconf.inner == V0_28_ROUTES + ["capabilities"]
    committed = json.loads(
        (Path(__file__).resolve().parent.parent / "docs" / "schema.json").read_text()
    )
    assert schema_paths[_key(ALL_ON)] == set(committed["paths"])


def test_the_registry_describes_the_full_surface_whatever_is_mounted():
    from stapel_core.django.surface import SURFACE_REGISTRY

    _urlconf_under(ALL_OFF)
    assert set(urls_v1.GATE_REGISTRY) == {
        "wallet", "catalog", "checkout", "subscriptions", "stripe_webhook",
        "internal_api", "reference_payments", "error_keys", "capabilities",
    }
    blocks = {n: b for n, b in SURFACE_REGISTRY.items() if n.startswith("billing.")}
    assert {n for n, b in blocks.items() if not b.mounted} == {
        "billing.wallet", "billing.checkout", "billing.stripe_webhook",
        "billing.internal_api", "billing.reference_payments",
    }
    for name in ("catalog", "subscriptions", "error_keys", "capabilities"):
        assert blocks[f"billing.{name}"].reason


def test_each_block_is_gated_by_its_exported_tuple():
    _urlconf_under({})
    registry = urls_v1.GATE_REGISTRY
    assert registry["wallet"].flags == urls_v1.CREDITS_FLAGS == ("BILLING_CREDITS",)
    assert registry["checkout"].flags == urls_v1.CREDIT_PURCHASES_FLAGS
    assert registry["stripe_webhook"].flags == urls_v1.STRIPE_WEBHOOK_FLAGS
    assert registry["internal_api"].flags == urls_v1.INTERNAL_API_FLAGS
    assert registry["reference_payments"].flags == urls_v1.REFERENCE_PAYMENTS_FLAGS
    for name in ("catalog", "subscriptions", "error_keys", "capabilities"):
        assert registry[name].flags == ()


def test_a_block_forced_on_against_its_axis_is_reported():
    """``enabled=True`` mounts a block the configuration turned off — on
    purpose, and the boot check says so."""
    from stapel_core.django import surface

    with override_settings(STAPEL_BILLING={"BILLING_REFERENCE_PAYMENTS": False}):
        assert urls_v1.get_reference_payments_urls(enabled=True)
        found = surface.check_surface()
    assert [f.id for f in found if "billing.reference_payments" in f.msg] == [
        surface.W001_BLOCK_MOUNTED_OFF
    ]


def test_the_environment_does_not_switch_an_axis(monkeypatch):
    """Booleans are env-closed: "false" in the environment is truthy."""
    from stapel_billing.conf import DEFAULTS, SURFACE_AXES, billing_settings

    for axis in SURFACE_AXES:
        monkeypatch.setenv(axis, "" if DEFAULTS[axis] else "true")
        monkeypatch.setenv(f"STAPEL_BILLING_{axis}", "" if DEFAULTS[axis] else "true")
    with override_settings(STAPEL_BILLING={}):
        billing_settings.reload()
        assert {a: getattr(billing_settings, a) for a in SURFACE_AXES} == {
            a: DEFAULTS[a] for a in SURFACE_AXES
        }


def test_the_shipped_defaults():
    from stapel_billing.conf import DEFAULTS

    assert {k: DEFAULTS[k] for k in AXES} == {
        "BILLING_CREDITS": True,
        "BILLING_CREDIT_PURCHASES": True,
        "BILLING_STRIPE_WEBHOOK": True,
        "BILLING_INTERNAL_API": True,
        "BILLING_REFERENCE_PAYMENTS": False,
    }


# ─── GET capabilities ─────────────────────────────────────────────────


#: No axis turns the survey on, and its keys are there all the same.
SURVEY_OFF = {
    "enabled": False, "required": False, "reasons": [], "comment_required": False,
    "comment_min_length": 0, "comment_max_length": 2000,
}


def _capabilities(client, settings, config, posture=None):
    from stapel_billing.conf import billing_settings

    settings.STAPEL_BILLING = config
    if posture is not None:
        settings.STAPEL_POSTURE = posture
    billing_settings.reload()
    response = client.get(f"{MOUNT}capabilities")
    assert response.status_code == 200, response.content
    return response.json()


@pytest.mark.django_db
def test_capabilities_with_every_axis_on(client, settings):
    assert _capabilities(client, settings, ALL_ON) == {
        "credits": {"wallet": True, "purchases": True},
        "webhooks": {"stripe": True},
        "internal_api": True,
        "reference_payments": True,
        "mock_driver": False,
        "cancel_survey": SURVEY_OFF,
    }


@pytest.mark.django_db
def test_capabilities_under_the_shipped_defaults(client, settings):
    assert _capabilities(client, settings, {}) == {
        "credits": {"wallet": True, "purchases": True},
        "webhooks": {"stripe": True},
        "internal_api": True,
        "reference_payments": False,
        "mock_driver": False,
        "cancel_survey": SURVEY_OFF,
    }


@pytest.mark.django_db
def test_capabilities_with_every_axis_off(client, settings):
    """Every key present, false."""
    assert _capabilities(client, settings, ALL_OFF) == {
        "credits": {"wallet": False, "purchases": False},
        "webhooks": {"stripe": False},
        "internal_api": False,
        "reference_payments": False,
        "mock_driver": False,
        "cancel_survey": SURVEY_OFF,
    }


@pytest.mark.django_db
def test_the_mock_driver_is_reported_in_the_prototype_stage_only(client, settings):
    from stapel_billing.tests import payment_host as host

    on = _capabilities(client, settings, ALL_ON, posture=host.PROTOTYPE)
    assert on["mock_driver"] is True
    off = _capabilities(client, settings, ALL_OFF, posture=host.PROTOTYPE)
    assert off["mock_driver"] is False
    live = _capabilities(client, settings, ALL_ON, posture=host.LIVE)
    assert live["mock_driver"] is False


def test_capabilities_is_public_and_unauthenticated():
    from rest_framework.permissions import AllowAny
    from stapel_core.django.api.permissions import ANONYMOUS_ALLOWED

    from stapel_billing.views import BillingCapabilitiesView

    assert BillingCapabilitiesView.permission_classes == [AllowAny]
    assert BillingCapabilitiesView.authentication_classes == []
    assert BillingCapabilitiesView.stapel_anonymous_access == ANONYMOUS_ALLOWED


# ─── The poll's beat entry ────────────────────────────────────────────


def _beat(**kwargs):
    from stapel_billing.tasks import get_billing_beat_schedule

    return get_billing_beat_schedule(**kwargs)


def test_the_beat_entry_follows_an_explicit_argument():
    assert "billing-poll-payments" in _beat(reference_payments=True)
    assert "billing-poll-payments" not in _beat(reference_payments=False)
    assert set(_beat(reference_payments=True)) - set(_beat(reference_payments=False)) == {
        "billing-poll-payments"
    }


def test_the_beat_entry_is_included_by_default_whatever_the_axis(settings):
    from stapel_billing.conf import billing_settings

    for axis in (True, False):
        settings.STAPEL_BILLING = {"BILLING_REFERENCE_PAYMENTS": axis}
        billing_settings.reload()
        assert _beat()["billing-poll-payments"]["task"] == "stapel_billing.tasks.poll_payments"


@pytest.mark.django_db
def test_the_poll_task_does_nothing_with_the_axis_off(
    settings, monkeypatch, django_assert_num_queries
):
    from stapel_billing import payments, services, tasks
    from stapel_billing.conf import billing_settings

    def touched(*args, **kwargs):
        raise AssertionError("the poll ran")

    settings.STAPEL_BILLING = {"BILLING_REFERENCE_PAYMENTS": False}
    billing_settings.reload()
    monkeypatch.setattr(payments, "poll_payments", touched)
    monkeypatch.setattr(services, "get_provider", touched)
    with django_assert_num_queries(0):
        assert tasks.poll_payments() == {}


# ─── Boot checks ──────────────────────────────────────────────────────


def _ids(settings, billing, **extra):
    from stapel_billing.checks import check_route_axes
    from stapel_billing.conf import billing_settings

    settings.STAPEL_BILLING = billing
    for key, value in extra.items():
        setattr(settings, key, value)
    billing_settings.reload()
    return [f.id for f in check_route_axes(None)]


@pytest.mark.parametrize("key, value", [
    ("MERCHANTS", {"*": {"provider": "mock", "account_id": "a"}}),
    ("MERCHANT_RESOLVER", "acme.billing.resolve_merchant"),
    ("REFERENCE_TYPES", {"invoice": {"quote_function": "acme.quote"}}),
    ("REFERENCE_PROVIDERS", {"acme": "acme.billing.Provider"}),
])
def test_e110_reference_settings_with_the_axis_off(settings, key, value):
    from stapel_billing.checks import check_route_axes

    assert _ids(settings, {key: value}) == ["stapel_billing.E110"]
    finding = check_route_axes(None)[0]
    assert f"STAPEL_BILLING[{key!r}]" in finding.msg
    assert 'STAPEL_BILLING["BILLING_REFERENCE_PAYMENTS"] = True' in finding.hint
    assert _ids(settings, {key: value, "BILLING_REFERENCE_PAYMENTS": True}) == []


def test_e110_is_silent_for_the_defaults(settings):
    from stapel_billing.conf import DEFAULTS

    assert _ids(settings, {}) == []
    assert _ids(settings, {"MERCHANT_RESOLVER": DEFAULTS["MERCHANT_RESOLVER"],
                           "MERCHANTS": {}, "REFERENCE_TYPES": {}}) == []


def test_e110_reads_a_flat_setting(settings):
    assert _ids(settings, {}, MERCHANTS={"*": {"provider": "mock"}}) == ["stapel_billing.E110"]


_BOOT = """
import json, logging, sys
logging.basicConfig(level=logging.WARNING, stream=sys.stdout, format="%(levelname)s %(message)s")
from django.conf import settings
from stapel_billing._codegen_settings import settings_kwargs
kwargs = settings_kwargs()
kwargs["STAPEL_BILLING"] = json.loads(sys.argv[1])
settings.configure(**kwargs)
import django
django.setup()
"""


def _boot_log(billing: dict) -> list[str]:
    """What a process logs when it starts, without ``manage.py check``
    (gunicorn, a celery worker): ``django.setup()`` in a clean interpreter."""
    proc = subprocess.run(
        [sys.executable, "-c", _BOOT, json.dumps(billing)],
        capture_output=True, text=True, cwd=str(Path(__file__).resolve().parent.parent),
    )
    assert proc.returncode == 0, proc.stderr[-4000:]
    return [line for line in proc.stdout.splitlines() if "stapel_billing.E110" in line]


def test_e110_is_logged_when_a_process_starts():
    """System checks do not run when gunicorn or a celery worker starts."""
    lines = _boot_log({"MERCHANTS": {"*": {"provider": "mock", "account_id": "a"}}})
    assert len(lines) == 1 and lines[0].startswith("ERROR ")
    assert "STAPEL_BILLING['MERCHANTS']" in lines[0]
    assert 'STAPEL_BILLING["BILLING_REFERENCE_PAYMENTS"] = True' in lines[0]
    assert _boot_log({"MERCHANTS": {"*": {"provider": "mock", "account_id": "a"}},
                      "BILLING_REFERENCE_PAYMENTS": True}) == []
    assert _boot_log({}) == []


def test_e111_purchases_need_the_wallet(settings):
    assert _ids(settings, {"BILLING_CREDITS": False}) == ["stapel_billing.E111"]
    assert _ids(settings, {"BILLING_CREDITS": False,
                           "BILLING_CREDIT_PURCHASES": False}) == []
    assert _ids(settings, {"BILLING_CREDIT_PURCHASES": False}) == []


def test_e112_axis_on_and_the_beat_schedule_does_not_poll(settings):
    on = {"BILLING_REFERENCE_PAYMENTS": True}
    assert _ids(settings, on, CELERY_BEAT_SCHEDULE=_beat(reference_payments=False)) == [
        "stapel_billing.E112"
    ]
    assert _ids(settings, on, CELERY_BEAT_SCHEDULE=_beat(reference_payments=True)) == []
    # A host without a beat schedule drives the callables itself: not seen.
    assert _ids(settings, on, CELERY_BEAT_SCHEDULE={}) == []


def test_a_poll_entry_with_the_axis_off_is_not_a_finding(settings):
    assert _ids(settings, {}, CELERY_BEAT_SCHEDULE=_beat()) == []
    assert _ids(settings, {}, CELERY_BEAT_SCHEDULE=_beat(reference_payments=True)) == []


@pytest.mark.django_db
@pytest.mark.parametrize("axis", [False, True])
def test_w111_refunds_an_older_release_stopped(settings, axis):
    from django.core.checks import WARNING

    from stapel_billing.checks import check_refunds_stopped_by_an_older_release
    from stapel_billing.conf import billing_settings
    from stapel_billing.models import Payment, PaymentRefund

    settings.STAPEL_BILLING = {"BILLING_REFERENCE_PAYMENTS": axis}
    billing_settings.reload()
    payment = Payment.objects.create(
        scope_key="s", payer_id="p", amount_minor=100, currency="USD",
        status="succeeded", provider="mock", method="card",
        idempotency_key="k-1", request_fingerprint="f",
    )
    refund = PaymentRefund.objects.create(payment=payment, amount_minor=50,
                                          idempotency_key="r-1", last_error="desk_changed")
    assert check_refunds_stopped_by_an_older_release(None, databases=["default"]) == []
    PaymentRefund.objects.filter(pk=refund.pk).update(last_error="poll_stopped")
    found = check_refunds_stopped_by_an_older_release(None, databases=["default"])
    assert [(f.id, f.level) for f in found] == [("stapel_billing.W111", WARNING)]
    assert "1 pending refund(s)" in found[0].msg and "default" in found[0].msg
    assert "close_stuck_refund" not in found[0].hint          # nothing to measure
    assert "record_refund_outcome" in found[0].hint
    assert "1 without a provider object" in found[0].hint
    assert "outcome='failed'" in found[0].hint                  # a payout is never recorded
    PaymentRefund.objects.filter(pk=refund.pk).update(provider_ref="re-1")
    found = check_refunds_stopped_by_an_older_release(None, databases=["default"])
    assert "close_stuck_refund" in found[0].hint and "record_refund_outcome" not in found[0].hint
    assert "1 with a provider object" in found[0].hint
    PaymentRefund.objects.create(payment=payment, amount_minor=20, idempotency_key="r-2",
                                 last_error="poll_stopped")
    found = check_refunds_stopped_by_an_older_release(None, databases=["default"])
    assert "2 pending refund(s)" in found[0].msg
    assert "close_stuck_refund" in found[0].hint and "record_refund_outcome" in found[0].hint
    PaymentRefund.objects.filter(idempotency_key="r-2").delete()
    assert check_refunds_stopped_by_an_older_release(None, databases=None) == []
    PaymentRefund.objects.filter(pk=refund.pk).update(status="failed")
    assert check_refunds_stopped_by_an_older_release(None, databases=["default"]) == []


def test_w111_is_registered_as_a_database_check():
    from django.core.checks import registry

    from stapel_billing.checks import check_refunds_stopped_by_an_older_release

    assert check_refunds_stopped_by_an_older_release in registry.registry.get_checks(
        include_deployment_checks=False)
    assert "database" in check_refunds_stopped_by_an_older_release.tags


@pytest.mark.django_db
def test_w110_open_payments_while_the_axis_is_off(settings):
    from stapel_billing.checks import check_dormant_reference_payments
    from stapel_billing.conf import billing_settings
    from stapel_billing.models import Payment

    settings.STAPEL_BILLING = {}
    billing_settings.reload()
    assert check_dormant_reference_payments(None, databases=["default"]) == []
    Payment.objects.create(
        scope_key="s", payer_id="p", amount_minor=100, currency="USD",
        status="pending", provider="mock", method="card",
        idempotency_key="k-1", request_fingerprint="f",
    )
    found = check_dormant_reference_payments(None, databases=["default"])
    assert [f.id for f in found] == ["stapel_billing.W110"]
    assert "1 open reference payment(s)" in found[0].msg
    settings.STAPEL_BILLING = {"BILLING_REFERENCE_PAYMENTS": True}
    billing_settings.reload()
    assert check_dormant_reference_payments(None, databases=["default"]) == []
