"""Single-module Django settings for stapel-billing's harnesses.

Single source of truth for the ``settings.configure(...)`` block shared by:

  - the pytest suite (``conftest.py``) — mounts billing on its canonical
    ``billing/api/`` urlconf (``stapel_billing.tests.urls``), the historical
    test layout (billing's tests already mount at the canonical prefix,
    unlike auth's historical bare mount); and
  - the contract-emission harness (``_codegen.py`` / ``make contract``) —
    mounts billing on the same canonical public API prefix
    (``stapel_billing.codegen_urls`` → ``billing/api/``) and enables
    drf-spectacular, so the emitted ``schema.json`` / ``flows.json`` paths are
    byte-identical to the monolith aggregate's billing slice
    (contract-pipeline.md §2).

Keeping one copy here means the harness and the tests can never drift in their
``INSTALLED_APPS`` / ``MIDDLEWARE`` / mock config — the exact hazard
contract-pipeline.md §3 calls out ("~30 lines that *reference* the already-existing
config, not a second copy of it").
"""
from __future__ import annotations


from stapel_core.testing import test_database


def settings_kwargs(
    *,
    root_urlconf: str = "stapel_billing.tests.urls",
    contract: bool = False,
) -> dict:
    """Return the ``settings.configure(**kwargs)`` for a single-module billing instance.

    ``root_urlconf`` selects the mount: the test urlconf
    (``stapel_billing.tests.urls``) for the test suite, or the codegen urlconf
    (``stapel_billing.codegen_urls``) for contract emission — both already mount
    at the canonical ``billing/api/`` prefix, so (unlike auth) this is not the
    mount-prefix fix; it exists to keep the two harnesses on one settings source.

    ``contract=True`` swaps in the *production* ``REST_FRAMEWORK`` (the canonical
    stapel-core config, inlined as plain dotted paths — importing it would trip the
    same chicken-and-egg as spectacular). This matters for byte-identity: the
    monolith emits with ``DEFAULT_SCHEMA_CLASS=PermissionAwareAutoSchema`` and the
    real permission/renderer classes, and DRF caches ``REST_FRAMEWORK`` on first
    access, so it must be right at ``configure()`` time — a post-hoc assignment is
    too late. The test suite keeps its historical config (``contract=False``: no
    ``REST_FRAMEWORK`` override at all, matching pre-extraction behavior).

    ``SPECTACULAR_SETTINGS`` is deliberately *not* set. drf-spectacular builds its
    settings singleton at *import* time (``getattr(settings, 'SPECTACULAR_SETTINGS',
    {})`` at module load), before a ``configure()``-based harness can populate it,
    so a Django-level ``SPECTACULAR_SETTINGS`` is silently ignored and the emitter
    runs on drf **defaults**. That is exactly what the monolith aggregate emits with
    too — its ``SPECTACULAR_SETTINGS`` is ignored the same way (the committed
    ``schema.json`` has ``info.title=""``, no ``bearerAuth`` scheme, no
    ``x-stapel-*`` extensions). The one knob that still must be forced,
    ``SCHEMA_PATH_PREFIX``, is patched on the singleton directly by the harness
    (see ``_codegen._configure``).
    """
    installed_apps = [
        "django.contrib.contenttypes",
        "django.contrib.auth",
        "django.contrib.sessions",
        "django.contrib.messages",
        # contrib.admin so the ModelAdmin registrations in admin.py
        # are importable (and covered) in tests.
        "django.contrib.admin",
        # CommonDjangoConfig ships the stapel_core management commands
        # (generate_error_keys, used by the errors.json drift gate).
        "stapel_core.django.apps.CommonDjangoConfig",
        "stapel_core.django.users",
        "rest_framework",
        "drf_spectacular",
        "stapel_billing",
    ]

    if contract:
        # Mirror stapel_core.django.settings.REST_FRAMEWORK exactly (the config the
        # monolith emits under). Inlined, not imported, to dodge the import-time
        # settings read; kept in lockstep by test_contract.py's identity gate.
        rest_framework = {
            "DEFAULT_AUTHENTICATION_CLASSES": [
                "stapel_core.django.jwt.authentication.JWTCookieAuthentication",
            ],
            "DEFAULT_PERMISSION_CLASSES": [
                "stapel_core.django.api.permissions.IsServiceRequest",
                "stapel_core.django.api.permissions.IsSuperUser",
            ],
            "DEFAULT_RENDERER_CLASSES": [
                "rest_framework.renderers.JSONRenderer",
                "rest_framework.renderers.BrowsableAPIRenderer",
            ],
            "DEFAULT_SCHEMA_CLASS": "stapel_core.django.openapi.schemas.PermissionAwareAutoSchema",
            "EXCEPTION_HANDLER": "stapel_core.django.api.errors.stapel_exception_handler",
        }
    else:
        # No REST_FRAMEWORK override in tests — historical behavior, preserved
        # verbatim by this extraction (the pre-extraction conftest never set it).
        rest_framework = None

    # stapel_core.testing owns the STAPEL_TEST_DATABASE_URL switch; whether a
    # real server was chosen is read from its answer, not from a second read
    # of the environment.
    database = test_database()
    kwargs = dict(
        SECRET_KEY="test-secret-key-not-for-production",
        INSTALLED_APPS=installed_apps,
        AUTH_USER_MODEL="users.User",
        # SQLite in memory, or the server STAPEL_TEST_DATABASE_URL names.
        # SQLite does not enforce varchar length — it stored an
        # 18-character provider status in a varchar(16) column happily,
        # while Postgres refused the INSERT and the webhook answered 500.
        # The column-width regression therefore has to be able to run
        # against a real server; it marks itself to skip without one.
        DATABASES={"default": database},
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
        USE_TZ=True,
        ROOT_URLCONF=root_urlconf,
        CACHES={
            "default": {
                "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            }
        },
        # In-memory bus — no Kafka/Redis broker needed
        STAPEL_BUS_BACKEND="stapel_core.bus.backends.memory.MemoryBus",
        # Synchronous in-process action delivery (no outbox table needed)
        # and schema validation ON so emits are checked against
        # schemas/emits/*.json in tests.
        STAPEL_COMM={
            "OUTBOX_ENABLED": False,
            "ACTION_TRANSPORT": "inprocess",
            "VALIDATE_SCHEMAS": True,
            # An emit outside a transaction is a defect in this module, not a
            # log line: money moved and the fact that says so must commit or
            # roll back together. Honest about its own reach — core only runs
            # this guard when the outbox is on, so with OUTBOX_ENABLED False
            # the line below binds a host that flips the outbox on, and NOT
            # this suite. What makes the suite red is the depth guard in
            # conftest.py, which is the one that can see through
            # pytest-django's own atomic wrapper.
            "EMIT_OUTSIDE_ATOMIC": "error",
        },
        MIDDLEWARE=[
            "django.middleware.common.CommonMiddleware",
            "stapel_core.django.jwt.middleware.ServiceAPIKeyMiddleware",
        ],
        SERVICE_API_KEY="",
        # Checkout/portal redirect fallbacks derive from this when the
        # request and STAPEL_BILLING don't provide URLs.
        FRONTEND_URL="https://front.example",
        # The contract and the suite describe the WHOLE surface: every route
        # axis on. The published schema is what the frontend pairs are
        # generated from, and it has to name every operation any deployment
        # may turn on. Tests of the shipped defaults build their own URLconf
        # (tests/test_route_axes.py).
        STAPEL_BILLING=dict(FULL_SURFACE),
        # Skip migrations — create tables directly from models. Fast, and
        # the default everywhere EXCEPT the Postgres job, which asks for
        # the opposite: `migrate --run-syncdb` creates unmigrated apps
        # BEFORE it applies migrations, so an unmigrated `users` table with
        # an FK to `auth_group` fails against a real server (SQLite does not
        # check the reference at creation and never noticed). Running the
        # real chain there is the better gate anyway: it is the only place
        # the AlterField that widens a column is actually executed.
        **(
            {}
            if "sqlite" not in database["ENGINE"]
            else {"MIGRATION_MODULES": {"users": None, "billing": None}}
        ),
    )
    if rest_framework is not None:
        kwargs["REST_FRAMEWORK"] = rest_framework
    return kwargs


#: Every route axis on. The contract emitter and the suite run against this.
FULL_SURFACE = {
    "BILLING_CREDITS": True,
    "BILLING_CREDIT_PURCHASES": True,
    "BILLING_STRIPE_WEBHOOK": True,
    "BILLING_INTERNAL_API": True,
    "BILLING_REFERENCE_PAYMENTS": True,
}

#: The axes whose PRODUCT default is off but which the suite's tests
#: (written before the axes existed) read as on. Overlaid on the test
#: process's settings object only (conftest.py), so a test that sets a
#: partial STAPEL_BILLING keeps reference payments on; the shipped defaults
#: are ``stapel_billing.conf.DEFAULTS``.
SUITE_OPEN_DEFAULTS = {"BILLING_REFERENCE_PAYMENTS": True}


# The multi-module common path prefix drf-spectacular auto-detects in the monolith
# aggregate. Forced on the drf-spectacular settings singleton by the harness so a
# single-module instance derives the same operationIds (see _codegen._configure and
# the SCHEMA_PATH_PREFIX note above). Uniform across all five pair-backends.
CODEGEN_SCHEMA_PATH_PREFIX = "/"
