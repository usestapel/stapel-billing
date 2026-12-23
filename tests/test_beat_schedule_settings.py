"""Schedule factories read no settings.

``get_billing_beat_schedule()`` is called from a host's settings module,
possibly above its ``STAPEL_BILLING``. A value read there is cached and
shadows the host's own.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

# ``{touch}`` is whatever reads django.conf.settings while this module is
# still being imported: from then on Django holds a half-built settings
# object and reports itself configured.
_SETTINGS = """
SECRET_KEY = "test"
INSTALLED_APPS = [
    "django.contrib.contenttypes",
    "django.contrib.auth",
    "stapel_core.django.apps.CommonDjangoConfig",
    "stapel_core.django.users",
    "rest_framework",
    "stapel_billing",
]
AUTH_USER_MODEL = "users.User"
DATABASES = {{"default": {{"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}}}}
ROOT_URLCONF = "host_urls"
{touch}

from stapel_billing.tasks import get_billing_beat_schedule

CELERY_BEAT_SCHEDULE = {{**get_billing_beat_schedule()}}

STAPEL_BILLING = {{"PAYMENT_PROVIDER": None, "BILLING_REFERENCE_PAYMENTS": True}}
"""

_BOOT = """
import json
import django
django.setup()
from django.core.checks import run_checks
from stapel_billing.conf import billing_settings
provider = billing_settings.PAYMENT_PROVIDER
print(json.dumps({
    "provider": None if provider is None else provider.__name__,
    "reference_payments": billing_settings.BILLING_REFERENCE_PAYMENTS,
    "checks": [m.id for m in run_checks()],
}))
"""

_EARLY_READ = "from django.conf import settings as _early\n_early.DEBUG"


@pytest.mark.parametrize("touch", ["", _EARLY_READ], ids=["plain", "settings-read-early"])
def test_the_hosts_billing_settings_are_not_shadowed(tmp_path, touch):
    (tmp_path / "host_settings.py").write_text(_SETTINGS.format(touch=touch))
    (tmp_path / "host_urls.py").write_text("urlpatterns = []\n")
    env = {k: v for k, v in os.environ.items() if not k.startswith("STRIPE_")}
    env["DJANGO_SETTINGS_MODULE"] = "host_settings"
    env["PYTHONPATH"] = os.pathsep.join(
        [str(tmp_path)] + [str(Path(p).resolve()) for p in
                           env.get("PYTHONPATH", "").split(os.pathsep) if p]
    )

    run = subprocess.run(
        [sys.executable, "-c", _BOOT], cwd=tmp_path, env=env,
        capture_output=True, text=True, timeout=120,
    )

    assert run.returncode == 0, run.stderr
    booted = json.loads(run.stdout.strip().splitlines()[-1])
    assert booted["provider"] is None
    assert booted["reference_payments"] is True
    assert "stapel_billing.E104" not in booted["checks"]
    # The axis is on and the factory got no argument.
    assert "stapel_billing.E112" not in booted["checks"]


@pytest.mark.parametrize("kwargs", [
    {},
    {"reference_payments": True, "plan_checkouts": True},
    {"reference_payments": False, "plan_checkouts": False},
])
def test_the_factory_touches_no_settings(monkeypatch, kwargs):
    from django.conf import LazySettings
    from stapel_core.conf import AppSettings

    from stapel_billing.tasks import get_billing_beat_schedule

    def touched(*args):
        raise AssertionError(f"settings read: {args[1:]}")

    with monkeypatch.context() as patched:
        patched.setattr(LazySettings, "__getattribute__", touched)
        patched.setattr(AppSettings, "__getattr__", touched)
        schedule = get_billing_beat_schedule(**kwargs)

    assert "billing-expire-holds" in schedule
    assert ("billing-poll-payments" in schedule) is kwargs.get("reference_payments", True)
    assert ("billing-settle-plan-checkouts" in schedule) is kwargs.get("plan_checkouts", True)


@pytest.mark.django_db
def test_the_settle_task_without_a_provider_touches_no_provider_and_raises_nothing(
    settings, monkeypatch, django_assert_num_queries
):
    from stapel_billing import services
    from stapel_billing.tasks import settle_plan_checkouts

    settings.STAPEL_BILLING = {**settings.STAPEL_BILLING, "PAYMENT_PROVIDER": None}

    def asked():
        raise AssertionError("the provider was asked")

    monkeypatch.setattr(services, "get_provider", asked)
    with django_assert_num_queries(2) as captured:
        assert settle_plan_checkouts() == {}

    # Unconfirmed duplicates are selected, abandoned checkout rows deleted.
    assert [q["sql"].split()[0] for q in captured.captured_queries] == ["SELECT", "DELETE"]


# Every value here differs from the library default.
_HOST_BILLING = """
STAPEL_BILLING = {
    "PAYMENT_PROVIDER": None,
    "PLANS": [
        {"slug": "free", "name": "Free", "price_cents": 0,
         "monthly_credits_included": 7, "storage_limit_bytes": 1,
         "description": "host free",
         "entitlements": {"workspaces.members.max": 2}},
        {"slug": "pro", "name": "Pro", "price_cents": 9900,
         "monthly_credits_included": 1234, "storage_limit_bytes": 2,
         "description": "host pro",
         "entitlements": {"workspaces.members.max": 11}},
    ],
    "CREDIT_PACKAGES": [
        {"slug": "starter", "name": "Starter", "credits": 500, "price_cents": 777},
    ],
    "BILLING_CREDIT_PURCHASES": False,
    "BILLING_REFERENCE_PAYMENTS": True,
    "HOLD_DEFAULT_TTL_SECONDS": 1234,
}
"""

_FACTORY_CALL = """
from stapel_billing.tasks import get_billing_beat_schedule

CELERY_BEAT_SCHEDULE = {**get_billing_beat_schedule()}
"""

_HOST_HEAD = _SETTINGS.partition("{touch}")[0].replace("{{", "{").replace("}}", "}")

_LEAF_OVERRIDE = """
STAPEL_BILLING = {
    **STAPEL_BILLING,
    "PLANS": [
        STAPEL_BILLING["PLANS"][0],
        {**STAPEL_BILLING["PLANS"][1], "price_cents": 4200,
         "entitlements": {"workspaces.members.max": 13}},
    ],
}
"""

_BOOT_EVERY_KEY = """
import json
import django
django.setup()
from django.conf import settings
from stapel_billing.catalog import get_credit_packages, get_plans
from stapel_billing.conf import DEFAULTS, billing_settings
declared = settings.STAPEL_BILLING
print(json.dumps({
    "keys": sorted(declared),
    "defaulted_by_host": sorted(k for k, v in declared.items() if v == DEFAULTS[k]),
    "shadowed": sorted(k for k, v in declared.items()
                       if getattr(billing_settings, k) != v),
    "plans": [[p.slug, p.price_cents, p.monthly_credits_included,
               p.entitlements.get("workspaces.members.max")] for p in get_plans()],
    "package_prices": [p.price_cents for p in get_credit_packages()],
}))
"""


def _boot(tmp_path, settings_module, script):
    (tmp_path / "host_urls.py").write_text("urlpatterns = []\n")
    env = {k: v for k, v in os.environ.items() if not k.startswith("STRIPE_")}
    env["DJANGO_SETTINGS_MODULE"] = settings_module
    env["PYTHONPATH"] = os.pathsep.join(
        [str(tmp_path)] + [str(Path(p).resolve()) for p in
                           env.get("PYTHONPATH", "").split(os.pathsep) if p]
    )
    run = subprocess.run(
        [sys.executable, "-c", script], cwd=tmp_path, env=env,
        capture_output=True, text=True, timeout=120,
    )
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout.strip().splitlines()[-1])


@pytest.mark.parametrize("touch", ["", _EARLY_READ], ids=["plain", "settings-read-early"])
@pytest.mark.parametrize("shape", ["single", "layered", "layered-leaf-override"])
def test_host_plans_limits_and_prices_are_not_shadowed(tmp_path, shape, touch):
    """In the layered shapes ``STAPEL_BILLING`` is defined in ``base`` above
    the factory call, and the settings module is a leaf importing it."""
    head = _HOST_HEAD + touch + "\n"
    pro = ["pro", 9900, 1234, 11]
    if shape == "single":
        (tmp_path / "host_settings.py").write_text(head + _FACTORY_CALL + _HOST_BILLING)
        module = "host_settings"
    else:
        package = tmp_path / "hostpkg"
        package.mkdir()
        (package / "__init__.py").write_text("")
        (package / "base.py").write_text(head + _HOST_BILLING + _FACTORY_CALL)
        leaf = "from .base import *\n"
        if shape == "layered-leaf-override":
            leaf += _LEAF_OVERRIDE
            pro = ["pro", 4200, 1234, 13]
        (package / "leaf.py").write_text(leaf)
        module = "hostpkg.leaf"

    booted = _boot(tmp_path, module, _BOOT_EVERY_KEY)

    assert booted["keys"] == sorted([
        "PAYMENT_PROVIDER", "PLANS", "CREDIT_PACKAGES", "BILLING_CREDIT_PURCHASES",
        "BILLING_REFERENCE_PAYMENTS", "HOLD_DEFAULT_TTL_SECONDS",
    ])
    assert booted["defaulted_by_host"] == []
    assert booted["shadowed"] == []
    assert booted["plans"] == [["free", 0, 7, 2], pro]
    assert booted["package_prices"] == [777]


def test_the_factory_imports_and_runs_without_settings(tmp_path):
    """No Django settings at all: an import or a call that reads them raises."""
    env = {k: v for k, v in os.environ.items() if k != "DJANGO_SETTINGS_MODULE"}
    script = (
        "import sys\n"
        "from django.conf import settings\n"
        "from stapel_billing.tasks import get_billing_beat_schedule\n"
        "assert 'billing-poll-payments' in get_billing_beat_schedule()\n"
        "assert not settings.configured\n"
        "assert 'stapel_billing.payments' not in sys.modules\n"
    )
    run = subprocess.run(
        [sys.executable, "-c", script], cwd=tmp_path, env=env,
        capture_output=True, text=True, timeout=120,
    )
    assert run.returncode == 0, run.stderr
