"""URL configuration for the billing app.

Composable per-block urlpatterns factories. Hosts either

    include('stapel_billing.urls')      # what the configuration enables

or assemble their own URLconf from the factories (mounted under their own
``v1/`` prefix)::

    from stapel_billing.urls import get_wallet_urls, get_reference_payments_urls
    urlpatterns = [*get_wallet_urls(), *get_reference_payments_urls()]

Each factory is gated by the ``BILLING_*`` route axes of
``stapel_billing.conf`` (``enabled=None``, the default, consults them;
``enabled=True/False`` overrides them). A block whose axis is off is not
mounted: 404, and absent from the OpenAPI schema.
"""

from typing import NamedTuple

from django.urls import path

from .errors import BillingErrorKeysView
from .payment_views import (
    MockCheckoutPageView,
    PaymentCallbackView,
    PaymentDetailView,
    PaymentListCreateView,
    PaymentMockView,
    PaymentOptionsView,
    PaymentQuoteView,
    PaymentRefundView,
    ScopePaymentListView,
)
from .views import (
    BillingCapabilitiesView,
    CatalogView,
    CheckoutView,
    SimulatedCheckoutView,
    CustomerPortalView,
    InternalDebitView,
    StripeWebhookView,
    SubscriptionCancelView,
    SubscriptionView,
    TransactionListView,
    WalletView,
)


class GateEntry(NamedTuple):
    """One gated URL block: which flags gate which url patterns (capability-config.md §2 p.2).

    ``flags`` compose with OR — the block is mounted while ANY flag is on,
    and disappears only when ALL of them are off. Empty flags = always on.
    """
    name: str
    flags: tuple
    patterns: tuple


#: Gate registry (capability-config.md §2 p.2): every factory declares
#: ``(name, gating flags, patterns)`` through ``_gated()`` — the declaration
#: lives where the gating executes. Describes the full surface whatever is
#: mounted; the capabilities.json emitter (``stapel_billing._capabilities``)
#: reads it.
GATE_REGISTRY: dict = {}

#: ``{block: why-always-on}`` for the blocks with no flag.
_ALWAYS_ON = {
    'catalog': "the public price list: a pricing page is drawn before anyone signs in",
    'subscriptions': "the portal, the subscription read and its cancel: a subscriber keeps "
                     "a way to see and end what they pay for whatever is still sold",
    'error_keys': "internal registry read by the translation collector; out of the product contract",
    'capabilities': "the frontend asks which billing surfaces exist before it renders any of them",
}

#: Gates of the blocks. ``GET capabilities`` reads these same tuples, so its
#: answer is what the URLconf mounts.
CREDITS_FLAGS = ('BILLING_CREDITS',)
CREDIT_PURCHASES_FLAGS = ('BILLING_CREDIT_PURCHASES',)
STRIPE_WEBHOOK_FLAGS = ('BILLING_STRIPE_WEBHOOK',)
INTERNAL_API_FLAGS = ('BILLING_INTERNAL_API',)
REFERENCE_PAYMENTS_FLAGS = ('BILLING_REFERENCE_PAYMENTS',)


def _gated(name, enabled, flags, patterns):
    """Register a URL block and apply its gate in one step.

    Records the block in GATE_REGISTRY unconditionally, then hands the
    decision to ``stapel_core.django.surface.gated_urls`` (which records it
    in core's SURFACE_REGISTRY for the boot checks). ``enabled=None``
    consults the flags; ``True/False`` overrides them. A block with no flags
    is always on and carries its reason from ``_ALWAYS_ON``.
    """
    from stapel_core.django.surface import gated_urls

    from .conf import billing_settings

    GATE_REGISTRY[name] = GateEntry(name, tuple(flags), tuple(patterns))
    return gated_urls(
        f"billing.{name}", flags, patterns,
        settings=billing_settings, enabled=enabled,
        reason='' if flags else _ALWAYS_ON[name],
    )


def get_wallet_urls(enabled=None):
    """The credit wallet and its ledger (``BILLING_CREDITS``, on by default)."""
    return _gated('wallet', enabled, CREDITS_FLAGS, [
        path("wallet", WalletView.as_view(), name="wallet"),
        path("wallet/transactions", TransactionListView.as_view(), name="wallet-transactions"),
    ])


def get_catalog_urls(enabled=None):
    """``GET products`` — credit packages and plans. Always on, public."""
    return _gated('catalog', enabled, (), [
        path("products", CatalogView.as_view(), name="catalog"),
    ])


def get_checkout_urls(enabled=None):
    """Buying credits — a package or a plan's bundle — and the staff
    simulated purchase (``BILLING_CREDIT_PURCHASES``, on by default)."""
    return _gated('checkout', enabled, CREDIT_PURCHASES_FLAGS, [
        path("checkout", CheckoutView.as_view(), name="checkout"),
        # Staff only, enforced in the view. The real post-payment path, without
        # the card — see SimulatedCheckoutView.
        path(
            "checkout/simulate",
            SimulatedCheckoutView.as_view(),
            name="checkout-simulate",
        ),
    ])


def get_subscription_urls(enabled=None):
    """The customer portal, the subscription and its cancel. Always on."""
    return _gated('subscriptions', enabled, (), [
        path("portal", CustomerPortalView.as_view(), name="customer-portal"),
        path("subscription", SubscriptionView.as_view(), name="subscription"),
        path("subscription/cancel", SubscriptionCancelView.as_view(), name="subscription-cancel"),
    ])


def get_stripe_webhook_urls(enabled=None):
    """``POST webhooks/stripe`` (``BILLING_STRIPE_WEBHOOK``, on by default)."""
    return _gated('stripe_webhook', enabled, STRIPE_WEBHOOK_FLAGS, [
        path("webhooks/stripe", StripeWebhookView.as_view(), name="stripe-webhook"),
    ])


def get_internal_urls(enabled=None):
    """Service-to-service debit (``BILLING_INTERNAL_API``, on by default)."""
    return _gated('internal_api', enabled, INTERNAL_API_FLAGS, [
        path("internal/debit", InternalDebitView.as_view(), name="internal-debit"),
    ])


def get_reference_payments_urls(enabled=None):
    """Reference payments (payments.py): create, list, options, quote, scope
    list, detail and refresh, refund, provider callbacks and the prototype
    mock driver (``BILLING_REFERENCE_PAYMENTS``, off by default)."""
    return _gated('reference_payments', enabled, REFERENCE_PAYMENTS_FLAGS, [
        path("payments", PaymentListCreateView.as_view(), name="payments"),
        path("payments/options", PaymentOptionsView.as_view(), name="payment-options"),
        path("payments/quote", PaymentQuoteView.as_view(), name="payment-quote"),
        path("payments/scope", ScopePaymentListView.as_view(), name="payments-scope"),
        path("payments/<uuid:payment_id>", PaymentDetailView.as_view(), name="payment-detail"),
        path("payments/<uuid:payment_id>/refund", PaymentRefundView.as_view(), name="payment-refund"),
        path("payments/<uuid:payment_id>/mock", PaymentMockView.as_view(), name="payment-mock"),
        path("payments/callbacks/<slug:provider>", PaymentCallbackView.as_view(),
             name="payment-callback"),
        # Prototype posture only (404 otherwise); not part of the API contract.
        path("payments/mock/<str:provider_ref>", MockCheckoutPageView.as_view(),
             name="payment-mock-checkout"),
    ])


def get_error_keys_urls(enabled=None):
    """Error-key registry for the stapel-translate collector (service/staff only). Always on."""
    return _gated('error_keys', enabled, (), [
        path("error-keys/", BillingErrorKeysView.as_view(), name="error-keys"),
    ])


def get_capabilities_urls(enabled=None):
    """``GET capabilities`` — which billing surfaces this deployment serves. Always on, public."""
    return _gated('capabilities', enabled, (), [
        path("capabilities", BillingCapabilitiesView.as_view(), name="billing-capabilities"),
    ])


urlpatterns = (
    get_wallet_urls()
    + get_catalog_urls()
    + get_checkout_urls()
    + get_subscription_urls()
    + get_stripe_webhook_urls()
    + get_internal_urls()
    + get_reference_payments_urls()
    + get_error_keys_urls()
    + get_capabilities_urls()
)
