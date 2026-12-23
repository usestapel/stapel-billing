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
def test_the_settle_task_does_nothing_without_a_provider(settings, monkeypatch):
    from stapel_billing import services
    from stapel_billing.tasks import settle_plan_checkouts

    settings.STAPEL_BILLING = {**settings.STAPEL_BILLING, "PAYMENT_PROVIDER": None}

    def asked():
        raise AssertionError("the provider was asked")

    monkeypatch.setattr(services, "get_provider", asked)
    assert settle_plan_checkouts() == {}
