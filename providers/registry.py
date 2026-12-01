"""The payment provider registry: where provider adapters plug in.

A provider adapter is its own distribution (``stapel-billing-<name>``) and its
own Django app. Its ``AppConfig.ready()`` registers the provider class by
name — the same convention the integration packages use with
``stapel_integrations_core`` — so a host enables an adapter by installing it
and adding the app to ``INSTALLED_APPS``; no library code is edited::

    class AcmePayConfig(AppConfig):
        name = "stapel_billing_acmepay"

        def ready(self):
            from stapel_billing.providers.registry import register_payment_provider

            register_payment_provider("acmepay", "stapel_billing_acmepay.provider.AcmePayProvider")

Everything provider-specific lives with the adapter: its settings namespace,
its system checks (registered from the same ``ready()``), and its callback
check (``PaymentProvider.verify_callback``). The core only dispatches by
name: ``payments/callbacks/{name}``, ``Merchant.provider`` and
``STAPEL_BILLING["REFERENCE_PROVIDERS"]`` all name a registry entry.

Resolution order for a name: ``REFERENCE_PROVIDERS`` (host settings, a dotted
path — the override seam), then registered adapters, then the built-ins
below. The built-ins are the prototype ``mock`` and the credit-purchase
``stripe`` provider (still shipped in this distribution; see MODULE.md for
its planned extraction).
"""
from __future__ import annotations

import threading
from typing import Union

#: Shipped with stapel-billing. ``stripe`` sells credit packages and plans
#: (``PAYMENT_PROVIDER``); it takes no reference payments.
BUILTIN_PROVIDERS = {
    "mock": "stapel_billing.providers.mock.MockProvider",
    "stripe": "stapel_billing.providers.stripe.StripeProvider",
}

_registered: dict = {}
_lock = threading.Lock()

Target = Union[str, type]


def register_payment_provider(name: str, target: Target, *, replace: bool = False) -> None:
    """Register *target* (a dotted path or a ``PaymentProvider`` subclass) as *name*.

    Idempotent for the same target (``ready()`` may run twice). Registering a
    different target under a taken name raises unless ``replace=True`` — two
    installed adapters claiming one name is a deployment error, not a race
    the last import should win.
    """
    name = str(name or "").strip()
    if not name or not name.replace("_", "").replace("-", "").isalnum():
        raise ValueError(f"invalid payment provider name {name!r}")
    with _lock:
        current = _registered.get(name)
        if current is not None and current != target and not replace:
            raise ValueError(
                f"payment provider {name!r} is already registered ({current!r})"
            )
        _registered[name] = target


def unregister_payment_provider(name: str) -> None:
    """Tests only."""
    with _lock:
        _registered.pop(name, None)


def provider_table() -> dict:
    """``{name: target}`` as resolved: built-ins < registered < settings."""
    from ..conf import billing_settings

    return {**BUILTIN_PROVIDERS, **_registered, **(billing_settings.REFERENCE_PROVIDERS or {})}


def provider_class(name: str):
    """The class (or instance) registered as *name*; ``LookupError`` if none."""
    from django.utils.module_loading import import_string

    target = provider_table().get(name)
    if not target:
        raise LookupError(f"no payment provider named {name!r}")
    return import_string(target) if isinstance(target, str) else target


def supports_reference_payments(name: str) -> bool:
    """Whether the provider *name* takes reference payments (an import, no I/O)."""
    try:
        cls = provider_class(name)
    except Exception:  # noqa: BLE001 — an unimportable provider takes nothing
        return False
    return bool(getattr(cls, "reference_payments", False))


__all__ = [
    "BUILTIN_PROVIDERS",
    "provider_class",
    "provider_table",
    "register_payment_provider",
    "supports_reference_payments",
    "unregister_payment_provider",
]
