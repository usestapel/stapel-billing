"""Payment provider abstraction.

Subclass :class:`PaymentProvider` and point
``STAPEL_BILLING["PAYMENT_PROVIDER"]`` at the dotted path to swap the
payment backend without forking::

    class MyProvider(PaymentProvider):
        name = "acme"
        ...

    STAPEL_BILLING = {"PAYMENT_PROVIDER": "myproject.billing.MyProvider"}

Providers must read their credentials lazily (at call time), never at
import time — tests and multi-tenant hosts change settings after import.
"""
from __future__ import annotations

import contextlib
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional, Tuple


class ProviderNotConfiguredError(RuntimeError):
    """The payment backend has no credentials, so it can serve nothing.

    Raised instead of returning a fabricated session/URL: a 200 carrying a
    made-up ``session_id`` tells the caller a payment is under way when no
    payment system was ever reached. Views translate it into a 502 —
    "the upstream cannot serve this" — never into a success.
    """


class CreditPurchasesDisabled(ProviderNotConfiguredError):
    """This deployment sells no credits: ``PAYMENT_PROVIDER`` is ``None``.

    A host that uses billing only for reference payments declares it has no
    credit-purchase provider at all. Every credit-purchase entry point then
    refuses with ``error.501.credit_purchases_disabled`` instead of reaching
    a provider. A subclass of :class:`ProviderNotConfiguredError`, so a call
    site that does not know it still refuses (502) and never fabricates.
    """


class NoProviderCustomerError(LookupError):
    """The account has no customer at the payment provider.

    Someone who never paid has nothing at the provider to manage. A link
    to a made-up address is not an answer: the browser follows it to a
    dead page, which is what a customer pressing "Manage" used to get.
    Views translate it into ``409 error.409.no_billing_account``.
    """


# ─── Reference payment types (since 0.26.0) ───────────────────────────
# Credentials are never read by the provider for these calls: every call
# receives the scope's ``Merchant`` (``merchants.py``), so one provider
# instance serves many merchants.


#: Answers of :meth:`PaymentProvider.expire_checkout_session`.
CHECKOUT_EXPIRED = "expired"
CHECKOUT_ALREADY_EXPIRED = "already_expired"
CHECKOUT_PAID = "paid"
#: The provider has no such session: it cannot be paid, or the key belongs to
#: another account.
CHECKOUT_MISSING = "missing"
#: Further answers of :meth:`PaymentProvider.checkout_session_state`.
CHECKOUT_OPEN = "open"
CHECKOUT_COMPLETE = "complete"


class ReferencePaymentsUnsupported(NotImplementedError):
    """This provider cannot take reference payments."""


class ProviderUnavailable(RuntimeError):
    """The provider did not answer usefully: transport, timeout, 3xx, 401,
    409, 429, 5xx, or an answer that is not what the endpoint returns.

    An infrastructure fact. It is never recorded as a payment status — the
    payment stays where it was and the caller (or the polling job) asks
    again with the same idempotence key.
    """


class ProviderRejected(RuntimeError):
    """The provider answered and refused the request (a 4xx about the request)."""

    def __init__(self, code: str, message: str = ""):
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class ProviderPaymentRequest:
    """What billing asks a provider to create. Amounts in minor units."""

    payment_id: str
    idempotence_key: str
    amount_minor: int
    currency: str
    method: str
    description: str
    return_url: str
    confirmation: str = "redirect"
    metadata: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class ProviderPayment:
    """A provider's payment object, as MEASURED by a create or a fetch.

    ``status`` is already mapped to billing's vocabulary
    (``models.PaymentStatus``); ``provider_status`` is the raw word.
    ``amount_minor`` / ``currency`` / ``account_id`` are what the provider
    says it holds — the numbers a money decision is checked against.
    """

    provider_ref: str
    status: str
    provider_status: str
    amount_minor: Optional[int]
    currency: str
    account_id: str = ""
    payment_id: str = ""
    confirmation: Mapping[str, Any] = field(default_factory=dict)
    paid: bool = False
    test: bool = False
    reason: str = ""
    expires_at: Optional[str] = None
    succeeded_at: Optional[str] = None
    refunded_minor: int = 0
    #: The provider holds the money and waits for a capture (two-stage).
    awaiting_capture: bool = False


@dataclass(frozen=True)
class ProviderRefund:
    provider_ref: str
    status: str  # models.RefundStatus vocabulary
    provider_status: str
    amount_minor: Optional[int]
    reason: str = ""
    #: The payment this refund belongs to, as the provider reports it
    #: (``fetch_refund``); checked against the payment before it is applied.
    payment_ref: str = ""


@dataclass(frozen=True)
class CallbackVerdict:
    """What a provider callback CLAIMS, after the provider's own checks.

    ``accepted`` says the request passed the transport check (source IP,
    signature — whatever the provider documents). It never carries a money
    decision: the service re-fetches ``provider_ref`` and decides on that.
    """

    accepted: bool
    provider_ref: str = ""
    event_type: str = ""
    payment_id: str = ""
    reason: str = ""
    #: Set when the callback is about a REFUND: the provider's refund id.
    #: ``provider_ref`` then names the refund's payment. The service
    #: re-fetches the refund (``fetch_refund``) and decides on that.
    refund_ref: str = ""


class PaymentProvider(ABC):
    """Base class for payment backends (Stripe by default)."""

    #: Short human-readable provider name ("stripe", "paddle", ...).
    name: str = ""

    #: True when the provider implements the reference-payment calls
    #: (``create_payment`` … ``verify_callback``). A merchant naming a
    #: provider without them is reported unavailable instead of failing at
    #: the first create.
    reference_payments: bool = False

    #: True when ``create_checkout_session`` accepts the keywords
    #: ``idempotence_key`` and ``expires_in_seconds`` on top of the five of
    #: its abstract signature. A plan checkout passes them only to a
    #: provider that declares this, so an adapter that copied the five
    #: keywords keeps working.
    checkout_session_options: bool = False

    def is_configured(self) -> bool:
        """Whether this provider can actually reach its payment system.

        Default ``True``: a third-party provider knows its own credentials
        and nothing here can introspect them, so the honest default is to
        believe it. Providers that can be *half* installed — the Stripe one
        ships with an empty key — override this, and
        ``checks.check_payment_provider_configured`` turns the answer into a
        deploy-time refusal instead of a runtime surprise.
        """
        return True

    @abstractmethod
    def create_checkout_session(
        self,
        *,
        user,
        package: Optional[str],
        plan: Optional[str],
        success_url: str,
        cancel_url: str,
    ) -> Tuple[str, str]:
        """Start a checkout for a one-off *package* or recurring *plan*.

        Returns a ``(checkout_url, session_id)`` tuple.
        """

    def expire_checkout_session(self, session_id: str) -> str:
        """Make an open checkout session unpayable.

        Answers :data:`CHECKOUT_EXPIRED` (expired now),
        :data:`CHECKOUT_ALREADY_EXPIRED` (it could not be paid anyway),
        :data:`CHECKOUT_MISSING` (the provider has no such session) or
        :data:`CHECKOUT_PAID` (the provider refused because the session is
        complete or being paid: a new session must not be created). Raise
        :class:`ProviderUnavailable` when the provider did not answer: the
        caller then keeps the session on record and asks again next time.

        Not abstract: the default raises :class:`NotImplementedError`. The
        older session then stays on record and payable until its lifetime
        ends, and an erasure waits for that or for an operator.
        """
        raise NotImplementedError(
            f"{type(self).__name__} cannot expire a checkout session."
        )

    def checkout_session_state(self, session_id: str) -> str:
        """Read a checkout session and change nothing.

        Answers :data:`CHECKOUT_OPEN` (it can still be paid),
        :data:`CHECKOUT_COMPLETE`, :data:`CHECKOUT_EXPIRED` or
        :data:`CHECKOUT_MISSING`; no answer raises. Not abstract: the default
        raises :class:`NotImplementedError`.
        """
        raise NotImplementedError(
            f"{type(self).__name__} cannot read a checkout session."
        )

    @abstractmethod
    def create_portal_session(self, *, customer_id: str, return_url: str) -> str:
        """Return a URL to the provider's self-service billing portal."""

    @abstractmethod
    def cancel_subscription(self, subscription_id: str) -> None:
        """Cancel the provider-side subscription (at period end).

        Must raise on a failed remote call — and on an unconfigured
        provider (:class:`ProviderNotConfiguredError`) — so callers do not
        mark the subscription cancelled locally while the provider keeps
        charging. Returning quietly is what makes a user believe they are
        no longer being billed.
        """

    def bounded_calls(self):
        """A context in which each call ends within seconds and is not retried.

        The closure and erasure calls run in it, because core may hold a
        database transaction open around them. The default bounds nothing.
        """
        return contextlib.nullcontext()

    def cancel_subscription_now(self, subscription_id: str) -> None:
        """End the provider-side subscription immediately, without a new charge.

        Returning means the provider confirmed that the subscription is
        ended, was already ended or does not exist. Anything else raises, a
        rejected or unauthorised key above all.
        Must be safe to repeat: a caller that got no answer asks again
        (with the provider's idempotency key if a repeat had an effect).

        Not abstract: the default raises :class:`NotImplementedError`, and
        an erasure then waits (``ERASURE_SUBSCRIPTION_CANCEL``).
        """
        raise NotImplementedError(
            f"{type(self).__name__} cannot end a subscription immediately."
        )

    def customer_exists(self, customer_id: str) -> bool:
        """Can the customer be read with this key? A deleted one counts.

        Asked when the provider does not know a subscription or a checkout
        session: only an account that knows the customer can say that. False
        means the provider answered that it has no such customer; no answer
        raises. Not abstract: the default raises :class:`NotImplementedError`,
        and an erasure then waits for an operator.
        """
        raise NotImplementedError(
            f"{type(self).__name__} cannot read a customer."
        )

    def resume_subscription(self, subscription_id: str) -> None:
        """Undo :meth:`cancel_subscription` before the period ends.

        Must raise on a failed remote call and be safe to repeat. Not
        abstract: a provider that cannot raises :class:`NotImplementedError`.
        """
        raise NotImplementedError(
            f"{type(self).__name__} cannot resume a subscription."
        )

    def fetch_subscription(self, subscription_id: str) -> Optional[dict]:
        """Re-read one provider subscription, as a plain dict.

        Used by ``services.reconcile_subscriptions()`` to repair rows that
        drifted because a webhook was missed, mis-parsed, or arrived in a
        payload shape this deployment did not understand. The shape
        returned is the provider's own subscription object — the same one
        its webhooks carry — because the repair path must read it with the
        SAME code the webhook path does, or the two disagree and the
        reconciliation becomes a second source of truth.

        Not abstract: a provider that cannot read a subscription back is a
        provider that cannot be reconciled, which is a missing capability
        and not a broken implementation. Raise
        :class:`NotImplementedError` — the caller reports it per row and
        goes on.
        """
        raise NotImplementedError(
            f"{type(self).__name__} cannot re-read a subscription, so "
            "subscriptions on this provider cannot be reconciled."
        )

    def fetch_invoice_payments(self, *, payment_intent: str) -> list[dict]:
        """The provider's invoice payments made by one payment intent.

        Each entry is the provider's own InvoicePayment object as a plain
        dict (``invoice``, ``status``, ``amount_paid``, ``payment``). Used to
        tie a refund or dispute to the invoice it paid when no ledger row
        recorded that link. An empty list means the provider knows of no
        such invoice payment. Raise :class:`ProviderUnavailable` on a failure
        worth retrying (connection, timeout, 401, rate limit, 5xx, an
        unreadable answer): the webhook that asked
        is answered with an error and redelivered. Raise
        :class:`ProviderRejected` when the provider refuses the question
        itself (a permanent 4xx, such as a key without access): the event
        goes on unattributed instead of being redelivered for days.

        Not abstract: a provider without invoices has nothing to return.
        Raise :class:`NotImplementedError` when the question cannot be
        asked at all.
        """
        raise NotImplementedError(
            f"{type(self).__name__} cannot list invoice payments."
        )

    @abstractmethod
    def verify_webhook(self, payload: bytes, signature: str) -> dict:
        """Parse + verify an incoming webhook. Returns the event dict.

        Raises ``ValueError`` on an invalid signature or unconfigured
        provider.
        """

    # ─── Reference payments (since 0.26.0) ───────────────────────────
    # Not abstract: a provider that only sells credit packages keeps
    # working, and asking it for a reference payment raises
    # ReferencePaymentsUnsupported.

    def _reference_unsupported(self, what: str):
        raise ReferencePaymentsUnsupported(
            f"{type(self).__name__} does not implement {what}: it cannot take "
            "reference payments."
        )

    def create_payment(self, *, merchant, request: "ProviderPaymentRequest") -> "ProviderPayment":
        """Create the payment at the provider. Must be idempotent on
        ``request.idempotence_key``: a retry returns the SAME object."""
        self._reference_unsupported("create_payment")

    def fetch_payment(self, *, merchant, provider_ref: str) -> "ProviderPayment":
        """Re-read one payment object — the only source a money decision uses."""
        self._reference_unsupported("fetch_payment")

    def capture_payment(self, *, merchant, provider_ref: str, amount_minor: int,
                        currency: str, idempotence_key: str) -> "ProviderPayment":
        """Capture a payment the provider holds (two-stage); see
        ``ProviderPayment.awaiting_capture``."""
        self._reference_unsupported("capture_payment")

    def refund_payment(self, *, merchant, provider_ref: str, amount_minor: int,
                       currency: str, idempotence_key: str) -> "ProviderRefund":
        """Refund (part of) a succeeded payment; idempotent on the key."""
        self._reference_unsupported("refund_payment")

    def fetch_refund(self, *, merchant, provider_ref: str) -> "ProviderRefund":
        """Re-read one refund object (since 0.26.1).

        What a pending refund is finalised on — after the provider's refund
        callback and by the polling job; a callback body is never believed.
        ``ProviderRefund.payment_ref`` must name the refund's payment.
        """
        self._reference_unsupported("fetch_refund")

    def verify_callback(self, *, body: bytes, headers: Mapping[str, str],
                        source_ip: Optional[str]) -> "CallbackVerdict":
        """Transport-level check of a callback and what it claims to be about.

        Never a money decision: the service re-fetches the object named here
        with ``fetch_payment`` and decides on what the provider answers."""
        self._reference_unsupported("verify_callback")
