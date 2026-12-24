"""``GET v1/capabilities`` — which billing surfaces this deployment mounts,
and what its cancel asks.

The answer and the URLconf read the same flag tuples (``urls_v1.*_FLAGS``).
The routes are fixed when the URLconf is imported; the answer is read per
request. A block forced on with ``get_*_urls(enabled=True)`` is mounted but
reported by its axis. Every key is always present.
"""
from __future__ import annotations


def surface_capabilities():
    """The :class:`~stapel_billing.dto.BillingCapabilities` of this deployment."""
    from stapel_core.django.surface import flags_on

    from . import urls_v1 as gates
    from .cancellation import survey_config
    from .conf import billing_settings as s
    from .dto import BillingCapabilities, CreditsCapabilities, WebhooksCapabilities
    from .providers.mock import mock_allowed

    reference_payments = flags_on(s, gates.REFERENCE_PAYMENTS_FLAGS)
    return BillingCapabilities(
        credits=CreditsCapabilities(
            wallet=flags_on(s, gates.CREDITS_FLAGS),
            purchases=flags_on(s, gates.CREDIT_PURCHASES_FLAGS),
        ),
        webhooks=WebhooksCapabilities(stripe=flags_on(s, gates.STRIPE_WEBHOOK_FLAGS)),
        internal_api=flags_on(s, gates.INTERNAL_API_FLAGS),
        reference_payments=reference_payments,
        mock_driver=reference_payments and mock_allowed(),
        cancel_survey=survey_config(),
    )


__all__ = ["surface_capabilities"]
