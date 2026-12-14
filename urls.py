"""Root URLconf for stapel-billing — v1 canon mount (api-versioning.md §2, §6).

Canon: ``/<mod>/api/v1/...`` — the version segment sits right after ``api/``.
Hosts keep mounting ``include('stapel_billing.urls')`` under their
``.../api/`` prefix; this module contributes the mandatory ``v1/``
sub-prefix. The URL set, the per-block factories and the gate registry live
in ``urls_v1.py`` and are re-exported here, so a host assembling its own
URLconf imports them from ``stapel_billing.urls`` (and mounts the factory
output under its own ``v1/`` prefix).
"""
from django.urls import include, path

from stapel_billing.urls_v1 import (  # noqa: F401  (re-export, see docstring)
    CREDIT_PURCHASES_FLAGS,
    CREDITS_FLAGS,
    GATE_REGISTRY,
    INTERNAL_API_FLAGS,
    REFERENCE_PAYMENTS_FLAGS,
    STRIPE_WEBHOOK_FLAGS,
    get_capabilities_urls,
    get_catalog_urls,
    get_checkout_urls,
    get_error_keys_urls,
    get_internal_urls,
    get_reference_payments_urls,
    get_stripe_webhook_urls,
    get_subscription_urls,
    get_wallet_urls,
)

__all__ = [
    'GATE_REGISTRY',
    'CREDITS_FLAGS', 'CREDIT_PURCHASES_FLAGS', 'STRIPE_WEBHOOK_FLAGS',
    'INTERNAL_API_FLAGS', 'REFERENCE_PAYMENTS_FLAGS',
    'get_capabilities_urls', 'get_catalog_urls', 'get_checkout_urls',
    'get_error_keys_urls', 'get_internal_urls', 'get_reference_payments_urls',
    'get_stripe_webhook_urls', 'get_subscription_urls', 'get_wallet_urls',
    'urlpatterns',
]

urlpatterns = [
    path('v1/', include('stapel_billing.urls_v1')),
]
