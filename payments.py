"""Reference payments: one provider payment for N host-owned references.

The flow, and the rule each step keeps:

1. **Quote** (``references.quote``): every item is priced by the host,
   server-side, at creation. The client's amount is never used; the client
   may send the amount it SHOWED (``expected_amount_minor``) and a payment
   is refused with the fresh quote when the two differ — the payer confirms
   the new sum instead of paying a stale one.
2. **Checkpoint** (``create_payment``), three phases. Phase 1, one short
   transaction: the ``Payment`` row (an INTENT: ``created`` with no
   ``provider_ref``), its items and facets, unique per
   ``(payer, idempotency_key)``, and the claim of each reference whose type
   does not allow repeat payments (``PaymentReferenceClaim``: one open or
   paid payment per reference, a second one is refused with ``409
   reference_not_payable``); committed. Phase 2, no transaction and no
   lock: the provider is asked, with the payment id as its idempotence key.
   Phase 3: the answer is applied under that payment's row lock only
   (``apply_snapshot``). One caller at a time may take an intent to the
   provider — the one whose conditional update of ``next_check_at`` (the
   lease, ``PAYMENT_POLL_FIRST_SECONDS`` long) succeeded; a concurrent
   caller with the same key gets the intent back as it stands. A retry —
   by the client, by the polling job — resumes the same provider payment
   and never creates a second one. An intent the provider never confirmed
   expires at the bound (``provider_unconfirmed``). These calls refuse to
   run inside a caller's transaction (:class:`ProviderCallInTransaction`).
3. **Measurement** (``apply_snapshot``): a status changes only on an object
   fetched from the provider (create answer, re-fetch after a callback, the
   polling job). A callback body is never believed for money.
4. **State machine**: ``created → pending → succeeded | failed | cancelled |
   expired``. A provider answer that contradicts a terminal state — a
   success after expiry, a cancellation after success, a success for a
   different amount, currency or merchant, a second success for an already
   paid reference — raises ``needs_review`` with a machine reason and emits
   ``payment.needs_review``; it is never applied silently and never dropped.
   A late ``pending`` after a terminal state is plain reordering and is
   recorded as ignored.
5. **Facts**: ``payment.completed`` / ``payment.failed`` /
   ``payment.needs_review`` / ``payment.refunded`` leave through the
   transactional outbox inside the transaction that changed the row, under
   the row lock, so each transition emits once.

Infrastructure failures (transport, 5xx, 429, bad credentials) raise
``ProviderUnavailable`` and leave the payment where it was with
``last_error`` set — they are never recorded as a payment status.
"""
from __future__ import annotations

import hashlib
import json
import logging
import time
from dataclasses import dataclass, replace
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Iterable, Mapping, Optional

from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone
from stapel_core.comm import emit

from .merchants import Merchant, resolve_merchant
from .providers.base import (
    PaymentProvider,
    ProviderNotConfiguredError,
    ProviderPayment,
    ProviderPaymentRequest,
    ProviderRefund,
    ProviderRejected,
    ProviderUnavailable,
    ReferencePaymentsUnsupported,
)
from .providers.registry import provider_class, provider_table, supports_reference_payments
from .references import (
    Quote,
    QuoteUnavailable,
    UnknownReferenceType,
    allows_repeat_payments,
    quote,
    single_item_only,
)

logger = logging.getLogger(__name__)

EVENT_COMPLETED = "payment.completed"
EVENT_FAILED = "payment.failed"
EVENT_NEEDS_REVIEW = "payment.needs_review"
EVENT_REFUNDED = "payment.refunded"
EVENT_REFUND_FAILED = "payment.refund_failed"
EVENT_REVIEW_CLEARED = "payment.review_cleared"

#: How many references one payment may carry.
MAX_ITEMS = 50

#: Provider idempotence keys are honoured for this long (typically 24 h).
#: A payment that never got a provider answer is re-submitted with its key
#: only inside this window; after it a re-submit could create a second one.
RESUBMIT_WINDOW = timedelta(hours=23)

#: Review reasons (``Payment.review_reason`` and the event's ``reason``).
REVIEW_LATE_SUCCESS = "late_success"
REVIEW_STATUS_AFTER_SUCCESS = "status_after_success"
REVIEW_AMOUNT_MISMATCH = "amount_mismatch"
REVIEW_CURRENCY_MISMATCH = "currency_mismatch"
REVIEW_RECIPIENT_MISMATCH = "recipient_mismatch"
REVIEW_REPEAT_REFERENCE = "repeat_reference_payment"
REVIEW_HELD_MISMATCH = "held_amount_mismatch"
REVIEW_REFUND_MISMATCH = "refund_amount_mismatch"
#: The scope's live merchant is no longer the desk the payment was created
#: through: no provider call is made with the other desk's credentials.
REVIEW_DESK_CHANGED = "desk_changed"
#: A provider object turned up for an intent already expired as
#: ``provider_unconfirmed`` (an answer that is not a success).
REVIEW_LATE_SUBMIT = "late_submit"
#: An object that saw a desk mismatch and was never measured through its
#: desk since stopped being polled (the polling give-up, the intent's bound,
#: a refund's polling): the provider may hold money for this payment. Check
#: it in the provider's cabinet for the desk named in ``desk_ref``. Owed by
#: every object carrying that evidence (``Payment.desk_changed_at``, a
#: pending ``PaymentRefund.desk_changed_at``); not cleared by time or
#: configuration; cleared (history row ``desk_measured``) when a measurement
#: through the desk leaves no owner, and the measured result then applies by
#: the usual rules.
REVIEW_DESK_UNREACHABLE = "desk_unreachable"
#: Billing stopped measuring an object of the payment without a final answer:
#: the payment (or one of its pending refunds) reached the end of its polling
#: tail while the provider kept answering non-final or could not be asked.
#: Its status is kept (nothing unmeasured counts against the customer). Owed
#: by every object carrying ``poll_gave_up_at``; cleared by a measurement that
#: finds the object final, or by ``resolve_review``.
REVIEW_POLL_GAVE_UP = "poll_gave_up"
#: The provider rejected a re-submit of a create whose first answer was lost
#: (a payment intent, or a refund on this payment): it may hold the object
#: the first submit made, and billing has no way to fetch it by its key. The
#: row stays open and is not re-sent; owed and cleared like ``poll_gave_up``
#: (a payment's also when its provider object turns up).
REVIEW_RESUBMIT_REJECTED = "resubmit_rejected"

#: Which reason a payment's ``review_reason`` shows, highest first: money
#: contradictions, then an unreachable desk, a stopped poll, a rejected
#: re-submit, a late success, a late submit, a changed desk. A new
#: reason takes the slot only when it ranks higher; the history
#: (``PaymentStatusChange``) keeps every reason, and each distinct reason
#: emits its ``payment.needs_review`` once, carrying that reason.
REVIEW_PRECEDENCE = (
    REVIEW_AMOUNT_MISMATCH,
    REVIEW_CURRENCY_MISMATCH,
    REVIEW_RECIPIENT_MISMATCH,
    REVIEW_HELD_MISMATCH,
    REVIEW_REFUND_MISMATCH,
    REVIEW_REPEAT_REFERENCE,
    REVIEW_STATUS_AFTER_SUCCESS,
    REVIEW_DESK_UNREACHABLE,
    REVIEW_POLL_GAVE_UP,
    REVIEW_RESUBMIT_REJECTED,
    REVIEW_LATE_SUCCESS,
    REVIEW_LATE_SUBMIT,
    REVIEW_DESK_CHANGED,
)
#: The reasons that mean "billing stopped measuring": owed by
#: ``poll_gave_up_at`` evidence.
_STOP_REASONS = (REVIEW_POLL_GAVE_UP, REVIEW_RESUBMIT_REJECTED)

#: ``resolution`` of a ``payment.needs_review`` fact: ``automatic`` — the
#: reason clears by itself (a ``payment.review_cleared`` follows);
#: ``manual`` — only a person ends it (``resolve_review``, or restoring
#: what a measurement needs and measuring again).
RESOLUTION_AUTOMATIC = "automatic"
RESOLUTION_MANUAL = "manual"
REVIEW_RESOLUTION = {
    reason: RESOLUTION_AUTOMATIC if reason == REVIEW_DESK_CHANGED else RESOLUTION_MANUAL
    for reason in REVIEW_PRECEDENCE
}

#: History reason of a ``desk_changed`` flag cleared because the desk
#: matched again.
DESK_MATCHED = "desk_matched"
#: History reason of a ``desk_unreachable`` cleared by a measurement through
#: the payment's desk.
DESK_MEASURED = "desk_measured"
#: History reason of a review a person ended (``resolve_review``). Episodes
#: restart after it: a reason recorded before it raises its fact again.
OPERATOR_RESOLVED = "review_resolved"
#: History reason of a person closing a stuck payment (``close_stuck_payment``).
OPERATOR_CLOSED = "operator_closed"
#: History reason (on the payment) of a person closing a stuck refund
#: (``close_stuck_refund``).
REFUND_OPERATOR_CLOSED = "refund_operator_closed"
#: History reason (on the payment) of a person recording the outcome of a
#: refund billing cannot measure (``record_refund_outcome``).
REFUND_OPERATOR_RECORDED = "refund_operator_recorded"
#: History reason of a person recording an intent billing cannot measure as
#: unpaid (``record_payment_outcome``); the ``status_reason`` it ends with.
OPERATOR_RECORDED = "operator_recorded"
RECORDED_BY_OPERATOR = "recorded_by_operator"
#: History reason of a person attaching the provider object of a payment
#: that lost its create answer (``attach_provider_object``).
OPERATOR_ATTACHED = "operator_attached"
#: History reason of a ``poll_gave_up`` / ``resubmit_rejected`` cleared by a
#: measurement that left no object owing it.
POLL_MEASURED = "poll_measured"

#: ``cleared_by`` of a ``payment.review_cleared`` fact.
CLEARED_BY_MEASUREMENT = "measurement"
CLEARED_BY_DESK_MATCHED = "desk_matched"
CLEARED_BY_OPERATOR = "operator"

#: Each poll run also compares up to this many times ``PAYMENT_POLL_BATCH``
#: rows waiting for their desk; those checks ask nobody and do not use the
#: batch.
DESK_SCAN_FACTOR = 10

#: At most one ``desk_changed`` review fact per payment in this period.
DESK_NOTIFY_INTERVAL = timedelta(hours=24)

#: ``status_reason`` of an intent the provider never confirmed within the
#: bound (``RESUBMIT_WINDOW``, or the polling give-up horizon if shorter).
REASON_PROVIDER_UNCONFIRMED = "provider_unconfirmed"

#: ``data.reason`` of a ``409 reference_not_payable`` refused by the
#: reference claim: another payment for the reference is open, or paid.
CLAIM_IN_PROGRESS = "payment_in_progress"
CLAIM_PAID = "paid"

#: ``last_error`` an older release wrote on a pending refund (or a late row)
#: whose polling it stopped. Still read: such a refund is not polled again.
#: Billing now records a stop as ``poll_gave_up_at`` evidence instead.
REFUND_POLL_STOPPED = "poll_stopped"
POLL_STOPPED = REFUND_POLL_STOPPED

#: ``_schedule_next_check`` results: the row entered its polling tail, or the
#: tail ended without a final answer.
_ENTERED_TAIL = "tail"
_GAVE_UP = "gave_up"

SOURCE_CREATE = "create"
SOURCE_CALLBACK = "callback"
SOURCE_POLL = "poll"
SOURCE_REFRESH = "refresh"
SOURCE_MOCK = "mock"
SOURCE_CAPTURE = "capture"
SOURCE_OPERATOR = "operator"

#: Currencies whose minor unit is the major unit (ISO 4217 exponent 0).
_ZERO_DECIMAL = {"JPY", "KRW", "VND", "CLP", "ISK", "UGX", "XAF", "XOF", "PYG", "RWF"}


# ─── Money ────────────────────────────────────────────────────────────


def exponent(currency: str) -> int:
    return 0 if (currency or "").upper() in _ZERO_DECIMAL else 2


def minor_to_decimal(amount_minor: int, currency: str) -> str:
    """``450000, "RUB"`` -> ``"4500.00"`` (exact; never through a float)."""
    exp = exponent(currency)
    value = Decimal(int(amount_minor)).scaleb(-exp)
    return f"{value:.{exp}f}"


def decimal_to_minor(value, currency: str) -> Optional[int]:
    """``"4500.00", "RUB"`` -> ``450000``; ``None`` when it is not a number.

    A value with more precision than the currency has is not rounded away
    silently: it is ``None`` (unmeasurable), and the caller decides.
    """
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not number.is_finite():
        return None
    scaled = number.scaleb(exponent(currency))
    if scaled != scaled.to_integral_value(rounding=ROUND_HALF_UP):
        return None
    return int(scaled)


# ─── Errors the HTTP layer turns into answers ────────────────────────


class PaymentError(Exception):
    """A refusal with an HTTP status and an error key (``errors.py``)."""

    def __init__(self, status: int, key: str, detail: str = "", data: Optional[dict] = None):
        super().__init__(detail or key)
        self.status = status
        self.key = key
        self.detail = detail
        self.data = data or {}


class ProviderCallInTransaction(RuntimeError):
    """A provider call was asked for inside the caller's open transaction.

    The rows written before the call would stay invisible (a callback finds
    nothing) and locked (a retry waits for the whole call) until the
    caller commits. Raised by ``create_payment``, ``refund_payment``,
    ``refresh_payment``, ``refresh_refund``, ``handle_callback``,
    ``poll_payments`` and ``apply_snapshot`` when it leads to a capture.
    Call them in autocommit: a
    host view under ``ATOMIC_REQUESTS`` is decorated with
    ``transaction.non_atomic_requests`` (or uses ``ProviderCallViewMixin``,
    as the payment views do), and code inside ``transaction.atomic()`` calls
    them from ``transaction.on_commit`` instead.
    """


class PaymentBusy(RuntimeError):
    """The payment's rows stayed busy: Postgres picked this transaction as a
    deadlock victim, or its lock wait timed out — twice in a row. Nothing
    was written (the transaction rolled back whole); ask again. A provider
    callback answers it with 503 (the provider redelivers), the poll counts
    it ``unavailable`` and reschedules the row."""


#: SQLSTATEs of a lost lock wait: deadlock_detected, lock_not_available.
_LOCK_CONFLICT_STATES = ("40P01", "55P03")


def _lock_conflict(exc: BaseException) -> bool:
    """*exc* is a deadlock or a lock timeout (Postgres), nothing else."""
    from django.db import OperationalError

    if not isinstance(exc, OperationalError):
        return False
    cause = exc.__cause__
    state = getattr(cause, "sqlstate", None) or getattr(cause, "pgcode", None)
    return state in _LOCK_CONFLICT_STATES


def _with_lock_retry(what: str, fn):
    """Run *fn* (one whole transaction) once more when it lost a lock wait;
    a second loss is :class:`PaymentBusy`. Inside an enclosing transaction
    nothing can be retried here: the loss propagates to the outermost one."""
    from django.db import OperationalError, connection

    for attempt in range(2):
        try:
            return fn()
        except OperationalError as exc:
            enclosed = any(not getattr(b, "_from_testcase", False)
                           for b in connection.atomic_blocks)
            if not _lock_conflict(exc) or enclosed:
                raise
            if attempt:
                logger.warning("billing: %s lost a lock wait twice; nothing written",
                               what, exc_info=True)
                raise PaymentBusy(f"{what}: lost a lock wait twice "
                                  f"({type(exc.__cause__).__name__})") from exc
            logger.warning("billing: %s lost a lock wait; trying once more", what)


def _lock_retried(fn):
    """:func:`_with_lock_retry` around a call that is one transaction and
    asks no provider (a person's record): re-run whole, it reads again."""
    import functools

    @functools.wraps(fn)
    def run(*args, **kwargs):
        return _with_lock_retry(fn.__name__, lambda: fn(*args, **kwargs))

    return run


def _refuse_inside_transaction(what: str) -> None:
    from django.db import connections, router

    from .models import Payment

    conn = connections[router.db_for_write(Payment)]
    open_block = any(not getattr(b, "_from_testcase", False) for b in conn.atomic_blocks)
    if open_block or (not conn.in_atomic_block and not conn.get_autocommit()):
        raise ProviderCallInTransaction(
            f"payments.{what} calls the payment provider and must not run inside a "
            "transaction (ATOMIC_REQUESTS or transaction.atomic()): decorate the view "
            "with transaction.non_atomic_requests (or use ProviderCallViewMixin), or "
            "call it after the commit (transaction.on_commit)"
        )


# ─── Providers ────────────────────────────────────────────────────────


def provider_names() -> tuple[str, ...]:
    """Every provider name the registry resolves (``providers/registry.py``)."""
    return tuple(sorted(provider_table()))


def get_reference_provider(name: str) -> PaymentProvider:
    """The provider registered under *name* (settings > adapters > built-ins)."""
    cls = provider_class(name)
    provider = cls() if isinstance(cls, type) else cls
    if not isinstance(provider, PaymentProvider):
        raise TypeError(f"REFERENCE_PROVIDERS[{name!r}] is not a PaymentProvider")
    return provider


#: ``payments/options`` ``reason`` while the merchant resolver raises.
RESOLVER_UNAVAILABLE = "resolver_unavailable"


class MerchantResolverFailed(ProviderUnavailable):
    """``MERCHANT_RESOLVER`` raised on a caller's path: nothing can be asked
    now. A transient condition, answered as "unavailable"."""


def _caller_merchant(scope_key: str) -> Optional[Merchant]:
    """:func:`resolve_merchant` for a caller's path: a resolver that raises
    is logged once with the scope and becomes
    :class:`MerchantResolverFailed`. The poll and the callbacks call the
    resolver directly and keep their own handling."""
    try:
        return resolve_merchant(scope_key)
    except Exception as exc:  # noqa: BLE001 — a failed lookup is transient
        logger.error("billing: merchant resolver failed for scope %s: %s", scope_key,
                     type(exc).__name__, exc_info=True)
        raise MerchantResolverFailed(f"merchant resolver failed: {type(exc).__name__}") from exc


def merchant_unavailable_reason(merchant: Optional[Merchant]) -> str:
    """Why *merchant* cannot take a payment now, or ``""`` when it can."""
    if merchant is None:
        return "not_configured"
    if not merchant.enabled:
        return merchant.reason or "disabled"
    if merchant.provider not in provider_names():
        return "unknown_provider"
    if not supports_reference_payments(merchant.provider):
        return "provider_unsupported"
    if merchant.provider == "mock":
        from .providers.mock import mock_allowed

        if not mock_allowed():
            return "mock_outside_prototype"
    elif not merchant.account_id or not merchant.secret:
        return "credentials_missing"
    return ""


# ─── Who may see a scope's payments ──────────────────────────────────


class PaymentScopeProvider:
    """Contract for ``STAPEL_BILLING["PAYMENT_SCOPE_PROVIDER"]``.

    Answers False for "no" and raises for "could not find out" — admitting
    on a failed lookup is how such a seam ends up open.
    """

    def has_capability(self, request, scope_key: str, capability: str) -> bool:
        raise NotImplementedError


class StaffPaymentScopeProvider(PaymentScopeProvider):
    """Default: only staff see or refund a scope's payments.

    Fail-closed on purpose; a multi-tenant host plugs a provider that asks
    its membership model (capability in the scope).
    """

    def has_capability(self, request, scope_key: str, capability: str) -> bool:
        user = getattr(request, "user", None)
        return bool(user is not None and getattr(user, "is_staff", False))


def scope_provider() -> PaymentScopeProvider:
    from .conf import billing_settings

    provider = billing_settings.PAYMENT_SCOPE_PROVIDER
    return provider() if isinstance(provider, type) else provider


def can_view_payment(request, payment) -> bool:
    from .conf import billing_settings

    user = getattr(request, "user", None)
    if user is not None and str(getattr(user, "pk", "")) == payment.payer_id and payment.payer_id:
        return True
    return scope_provider().has_capability(
        request, payment.scope_key, str(billing_settings.PAYMENTS_VIEW_CAPABILITY)
    )


# ─── Quotes ───────────────────────────────────────────────────────────


@dataclass(frozen=True)
class QuoteSet:
    scope_key: str
    currency: str
    amount_minor: int
    quotes: tuple
    merchant: Optional[Merchant]
    unavailable_reason: str


def _normalise_items(items: Iterable[Mapping]) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    seen = set()
    for raw in items or []:
        ref_type = str((raw or {}).get("reference_type") or "").strip()
        ref_key = str((raw or {}).get("reference_key") or "").strip()
        if not ref_type or not ref_key:
            raise PaymentError(400, "error.400.payment_items_invalid")
        if (ref_type, ref_key) in seen:
            raise PaymentError(400, "error.400.payment_items_invalid", "duplicate item")
        seen.add((ref_type, ref_key))
        pairs.append((ref_type, ref_key))
    if not pairs or len(pairs) > MAX_ITEMS:
        raise PaymentError(400, "error.400.payment_items_invalid")
    if len(pairs) > 1:
        # A single-only type's consumer reads the one-reference shape of the
        # payment facts, which a multi-item payment does not carry: its item
        # would be paid and never settled. Refused before anything is quoted.
        single = sorted({t for t, _ in pairs if single_item_only(t)})
        if single:
            raise PaymentError(400, "error.400.payment_items_single_only",
                               ", ".join(single), data={"reference_types": single})
    return pairs


def quote_items(items: Iterable[Mapping], *, payer_id: str) -> QuoteSet:
    """Price every item for *payer_id* and check they can share one payment.

    Raises :class:`PaymentError`: an unknown type (400), a quote that could
    not be measured (503 — nothing is charged on a guess), an item that is
    not payable (409, with every item's verdict in ``data``), items of
    different scopes or currencies (400).
    """
    pairs = _normalise_items(items)
    quotes: list[Quote] = []
    for ref_type, ref_key in pairs:
        try:
            quotes.append(quote(ref_type, ref_key, payer_id=payer_id))
        except UnknownReferenceType:
            raise PaymentError(400, "error.400.reference_type_unknown", ref_type)
        except QuoteUnavailable as exc:
            logger.warning("billing: quote unavailable: %s", exc)
            raise PaymentError(503, "error.503.quote_unavailable")
    refused = [q for q in quotes if not q.payable]
    if refused:
        raise PaymentError(
            409, "error.409.reference_not_payable",
            data={"items": [_quote_dict(q) for q in quotes]},
        )
    scopes = {q.scope_key for q in quotes}
    currencies = {q.currency for q in quotes}
    if len(scopes) != 1 or len(currencies) != 1:
        raise PaymentError(400, "error.400.payment_items_mixed")
    scope_key = scopes.pop()
    currency = currencies.pop()
    try:
        merchant = _caller_merchant(scope_key)
    except MerchantResolverFailed as exc:
        raise PaymentError(503, "error.503.quote_unavailable") from exc
    reason = merchant_unavailable_reason(merchant)
    if not reason and merchant is not None and merchant.currency != currency:
        reason = "currency_not_supported"
    return QuoteSet(
        scope_key=scope_key,
        currency=currency,
        amount_minor=sum(q.amount_minor for q in quotes),
        quotes=tuple(quotes),
        merchant=merchant,
        unavailable_reason=reason,
    )


def _quote_dict(q: Quote) -> dict:
    return {
        "reference_type": q.reference_type,
        "reference_key": q.reference_key,
        "payable": q.payable,
        "amount_minor": q.amount_minor,
        "currency": q.currency,
        "description": q.description,
        "reason": q.reason,
    }


# ─── Return URL ───────────────────────────────────────────────────────


def resolve_return_url(explicit: Optional[str]) -> str:
    """A request-supplied return URL is allowlisted; otherwise the fallback.

    Allowed: an http(s) URL on an allowlisted origin (``redirects.py``), or
    a URL that starts with one of ``PAYMENT_RETURN_URL_PREFIXES`` (an app's
    deep link). Fallback: ``PAYMENT_RETURN_URL``, then
    ``FRONTEND_URL + /billing/payments``.
    """
    from stapel_core.django.api.errors import StapelValidationError

    from . import redirects
    from .conf import billing_settings

    if explicit:
        prefixes = [str(p) for p in (billing_settings.PAYMENT_RETURN_URL_PREFIXES or []) if p]
        if any(explicit.startswith(p) for p in prefixes) and len(explicit) <= 2048:
            return explicit
        try:
            return redirects.resolve(explicit, "PAYMENT_RETURN_URL", "/billing/payments")
        except StapelValidationError as exc:
            raise PaymentError(400, "error.400.redirect_url_not_allowed") from exc
    try:
        return redirects.resolve(None, "PAYMENT_RETURN_URL", "/billing/payments")
    except StapelValidationError as exc:
        raise PaymentError(400, "error.400.redirect_url_not_configured") from exc


# ─── Create ───────────────────────────────────────────────────────────


def _fingerprint(pairs, method: str, confirmation: str) -> str:
    body = json.dumps({"items": sorted(pairs), "method": method, "confirmation": confirmation})
    return hashlib.sha256(body.encode()).hexdigest()


def _provider_description(quotes) -> str:
    parts = [q.description for q in quotes if q.description]
    text = "; ".join(parts) or "Payment"
    return text[:128]


def create_payment(
    *,
    payer_id: str,
    items: Iterable[Mapping],
    method: str,
    idempotency_key: str,
    return_url: Optional[str] = None,
    expected_amount_minor: Optional[int] = None,
    confirmation: str = "redirect",
):
    """Create (or resume) a payment. Returns ``(payment, created)``.

    The same ``(payer, idempotency_key)`` always answers with the same
    payment; reusing the key for different items or method is refused
    (409). An intent nobody is taking to the provider right now is
    submitted again with the same provider idempotence key; while another
    caller is, the intent is returned as it stands (``created``, nothing to
    open yet) and the client reads it again.
    """
    from .models import Payment, PaymentItem, PaymentItemFacet, PaymentStatus

    _refuse_inside_transaction("create_payment")
    payer_id = str(payer_id)
    key = str(idempotency_key or "").strip()
    if not key or len(key) > 255:
        raise PaymentError(400, "error.400.idempotency_key_invalid")
    pairs = _normalise_items(items)
    fingerprint = _fingerprint(pairs, method, confirmation)

    existing = Payment.objects.filter(payer_id=payer_id, idempotency_key=key).first()
    if existing is not None:
        return _resume(existing, fingerprint), False

    qs = quote_items(items, payer_id=payer_id)
    if qs.unavailable_reason:
        raise PaymentError(
            409, "error.409.payments_unavailable", qs.unavailable_reason,
            data={"reason": qs.unavailable_reason},
        )
    merchant = qs.merchant
    if method not in merchant.methods:
        raise PaymentError(400, "error.400.payment_method_unavailable", method)
    if expected_amount_minor is not None and int(expected_amount_minor) != qs.amount_minor:
        raise PaymentError(
            409, "error.409.payment_amount_changed",
            data={
                "amount_minor": qs.amount_minor,
                "currency": qs.currency,
                "items": [_quote_dict(q) for q in qs.quotes],
            },
        )
    url = resolve_return_url(return_url)

    try:
        with transaction.atomic():
            payment = Payment.objects.create(
                payer_id=payer_id,
                scope_key=qs.scope_key,
                provider=merchant.provider,
                merchant_account_id=merchant.account_id,
                method=method,
                currency=qs.currency,
                amount_minor=qs.amount_minor,
                idempotency_key=key,
                request_fingerprint=fingerprint,
                return_url=url,
                description=_provider_description(qs.quotes)[:255],
                recipient_name=(merchant.recipient_name or "")[:255],
                desk_ref=merchant.desk_ref,
                test=merchant.test,
                simulated=merchant.provider == "mock",
                confirmation={"type": confirmation},
                next_check_at=timezone.now() + timedelta(seconds=_poll_first()),
            )
            for position, q in enumerate(qs.quotes):
                item = PaymentItem.objects.create(
                    payment=payment,
                    position=position,
                    reference_type=q.reference_type,
                    reference_key=q.reference_key,
                    amount_minor=q.amount_minor,
                    description=q.description,
                )
                PaymentItemFacet.objects.bulk_create([
                    PaymentItemFacet(item=item, payment=payment, key=k, value=v)
                    for k, v in q.facets.items()
                ])
            _claim_references(payment, pairs)
            _record_change(payment, "", PaymentStatus.CREATED, True, "", SOURCE_CREATE, "")
    except IntegrityError:
        existing = Payment.objects.filter(payer_id=payer_id, idempotency_key=key).first()
        if existing is None:
            raise
        return _resume(existing, fingerprint), False

    _submit(payment, merchant)
    payment.refresh_from_db()
    return payment, True


def _claim_references(payment, pairs) -> None:
    """Claim every reference of *payment* whose type does not allow repeat
    payments, inside the transaction that inserts it.

    Each INSERT runs in its own savepoint, so a conflict leaves the outer
    transaction usable. On a conflict the holder decides
    (:func:`_claim_holder_verdict`): an open holder refuses with
    ``payment_in_progress``, a paid one with ``paid``; a holder that ended
    unpaid or was refunded in full loses its claim and the INSERT is tried
    exactly once more. A second conflict refuses. References are claimed in
    sorted order, so two payments sharing several never wait on each other
    crosswise. A step Postgres picks as a deadlock victim (a late success
    holding the holder's row waits on this payment's earlier claim) rolls
    back to its savepoint, its locks with it, and counts as a conflict:
    tried once more, then ``payment_in_progress``.
    """
    for ref_type, ref_key in sorted(pairs):
        if allows_repeat_payments(ref_type):
            continue
        if _paid_on(ref_type, ref_key):
            raise PaymentError(
                409, "error.409.reference_not_payable", f"{ref_type}:{ref_key}",
                data={"reason": CLAIM_PAID, "reference_type": ref_type,
                      "reference_key": ref_key},
            )
        for attempt in range(2):
            reason = _claim_step(payment, ref_type, ref_key)
            if reason == "":
                break
            if reason != _CLAIM_AGAIN or attempt:
                raise PaymentError(
                    409, "error.409.reference_not_payable", f"{ref_type}:{ref_key}",
                    data={"reason": CLAIM_IN_PROGRESS if reason == _CLAIM_AGAIN else reason,
                          "reference_type": ref_type, "reference_key": ref_key},
                )


#: :func:`_claim_step`: the reference may be free on a second try.
_CLAIM_AGAIN = "again"


def _claim_step(payment, ref_type: str, ref_key: str) -> str:
    """One try at the claim, in a savepoint: ``""`` claimed; the holder's
    verdict (``payment_in_progress`` / ``paid``); or :data:`_CLAIM_AGAIN`
    — a stale claim was collected, or the step lost a lock wait."""
    try:
        with transaction.atomic():
            try:
                with transaction.atomic():
                    _insert_claim(payment, ref_type, ref_key)
                return ""
            except IntegrityError:
                return _claim_holder_verdict(ref_type, ref_key) or _CLAIM_AGAIN
    except Exception as exc:
        if not _lock_conflict(exc):
            raise
        logger.warning("billing: payment %s lost a lock wait claiming %s:%s",
                       payment.pk, ref_type, ref_key)
        return _CLAIM_AGAIN


def _insert_claim(payment, ref_type: str, ref_key: str) -> None:
    from .models import PaymentReferenceClaim

    PaymentReferenceClaim.objects.create(reference_type=ref_type, reference_key=ref_key,
                                         payment=payment)


def _claim_holder_verdict(ref_type: str, ref_key: str) -> str:
    """Why the reference cannot be claimed now, or ``""`` to try again.

    The holder's row is locked first (the order every status change takes:
    payment row, then its claim), then read as committed: ``created`` /
    ``pending`` is ``payment_in_progress``. Any payment for the reference —
    the holder or another — that ``succeeded`` and is not refunded in full
    (:func:`_paid_on`) makes it ``paid``. Otherwise the holder ended without
    releasing its claim (a release older than the claim): the claim is
    deleted here, in the caller's transaction. A claim already gone answers
    ``""`` as well.
    """
    from .models import Payment, PaymentReferenceClaim

    claim = (PaymentReferenceClaim.objects
             .filter(reference_type=ref_type, reference_key=ref_key)
             .values_list("pk", "payment_id").first())
    if claim is None:
        return ""
    claim_pk, holder_pk = claim
    holder = Payment.objects.select_for_update().filter(pk=holder_pk).first()
    if holder is not None and holder.status in _OPEN:
        return CLAIM_IN_PROGRESS
    if _paid_on(ref_type, ref_key):
        return CLAIM_PAID
    PaymentReferenceClaim.objects.filter(pk=claim_pk, payment_id=holder_pk).delete()
    return ""


def _captured_minor(payment) -> int:
    """What the payment actually took: the provider's measured amount when
    it said one (an overpayment counts), else the asked amount."""
    if payment.provider_amount_minor is not None:
        return payment.provider_amount_minor
    return payment.amount_minor


def _paid_on(ref_type: str, ref_key: str) -> bool:
    """A payment for the reference succeeded and is not refunded in full
    (:func:`_captured_minor`) — whether or not it holds the claim (paid
    before the claim existed, or a claim taken by another payment). Read as
    committed: a payment being moved to ``succeeded`` right now is not
    counted (a late success writes its status after taking its claim)."""
    from django.db.models import F
    from django.db.models.functions import Coalesce

    from .models import Payment, PaymentItem

    ids = PaymentItem.objects.filter(reference_type=ref_type, reference_key=ref_key
                                     ).values_list("payment_id", flat=True)
    paid = Payment.objects.filter(pk__in=ids, status="succeeded")
    return paid.filter(refunded_minor__lt=Coalesce(F("provider_amount_minor"),
                                                    F("amount_minor"))).exists()


def _reclaim(payment) -> None:
    """A payment that ended unpaid turned out paid (a late success): take its
    references back, under its row lock (held by the caller), each INSERT
    in its own savepoint. A claim whose holder ended is collected once (its
    own, if an older release never released it, is collected and taken
    again: the payment is not paid yet as committed); a reference another
    live or paid payment holds stays with it — the late
    success is flagged for a person, and that payment as a repeat when it
    succeeds.

    The caller holds the row locks of every payment sharing a reference, so
    a create claiming the same references (its claim not committed yet) can
    be waiting for one of them while this INSERT waits for its claim. Each
    try waits at most ``PAYMENT_CLAIM_LOCK_TIMEOUT_MS`` (Postgres
    ``lock_timeout``, set for the try's savepoint only); past it the
    reference is left to that create, as above. The payment is booked paid
    either way."""
    pairs = sorted(set(payment.items.values_list("reference_type", "reference_key")))
    for ref_type, ref_key in pairs:
        if allows_repeat_payments(ref_type):
            continue
        for _attempt in range(2):
            try:
                with transaction.atomic(), _short_lock_wait():
                    try:
                        with transaction.atomic():
                            _insert_claim(payment, ref_type, ref_key)
                        claimed, held = True, False
                    except IntegrityError:
                        claimed, held = False, bool(_claim_holder_verdict(ref_type, ref_key))
            except Exception as exc:
                if not _lock_conflict(exc):
                    raise
                logger.error(
                    "billing: payment %s succeeded late; reference %s:%s is being claimed "
                    "by another payment (lock wait lost: %s) — left with it, a person "
                    "reconciles the pair", payment.pk, ref_type, ref_key,
                    type(exc.__cause__).__name__)
                break
            if claimed:
                break
            if held:
                logger.error(
                    "billing: payment %s succeeded late; reference %s:%s is held by "
                    "another payment — left with it, a person reconciles the pair",
                    payment.pk, ref_type, ref_key)
                break


class _short_lock_wait:
    """Inside a savepoint: Postgres waits at most ``PAYMENT_CLAIM_LOCK_TIMEOUT_MS``
    for a lock, then raises (``lock_not_available``). The previous value is
    put back on the way out; a rolled-back savepoint undoes it by itself.
    No-op elsewhere."""

    def __enter__(self):
        from django.db import connection

        from .conf import billing_settings

        self.previous = None
        if connection.vendor != "postgresql":
            return self
        ms = max(1, int(billing_settings.PAYMENT_CLAIM_LOCK_TIMEOUT_MS or 0))
        with connection.cursor() as cur:
            cur.execute("SELECT current_setting('lock_timeout'), "
                        "set_config('lock_timeout', %s, true)", [f"{ms}ms"])
            self.previous = cur.fetchone()[0]
        return self

    def __exit__(self, exc_type, exc, tb):
        if self.previous is not None and exc_type is None:
            from django.db import connection

            with connection.cursor() as cur:
                cur.execute("SELECT set_config('lock_timeout', %s, true)", [self.previous])
        return False


def _release_claims(payment) -> None:
    """Give up *payment*'s claims (it ended unpaid, or was refunded in full).
    Idempotent: a payment without a claim, or whose claim was collected,
    releases nothing, and another payment's claim is never touched."""
    from .models import PaymentReferenceClaim

    PaymentReferenceClaim.objects.filter(payment_id=payment.pk).delete()


def _resume(payment, fingerprint: str):
    if payment.request_fingerprint != fingerprint:
        raise PaymentError(409, "error.409.idempotency_key_reused")
    if _is_intent(payment):
        if timezone.now() - payment.created_at > _intent_bound():
            # The provider no longer remembers the key: a re-submit could
            # open a second provider payment for the same request. The
            # intent expires (unless a submit's lease may still run) and is
            # returned as it then stands.
            _expire_unconfirmed(payment.id, SOURCE_CREATE)
            payment.refresh_from_db()
            return payment
        try:
            merchant = _caller_merchant(payment.scope_key)
        except MerchantResolverFailed as exc:
            raise PaymentError(502, "error.502.payment_provider_unavailable") from exc
        if _desk_changed(payment, merchant):
            _desk_mismatch(payment.id, SOURCE_CREATE)
        elif merchant is None:
            raise PaymentError(409, "error.409.payments_unavailable", "not_configured",
                               data={"reason": "not_configured"})
        else:
            _desk_matches(payment, SOURCE_CREATE)
            if not _claim_submit(payment):
                if _past_bound(payment):
                    _expire_unconfirmed(payment.id, SOURCE_CREATE)
                payment.refresh_from_db()
                return payment
            _submit(payment, merchant)
        payment.refresh_from_db()
    return payment


def _is_intent(payment) -> bool:
    """Written locally, never answered by the provider."""
    return payment.status == "created" and not payment.provider_ref


def _intent_bound() -> timedelta:
    """How long an unanswered intent may still be taken to the provider."""
    from .conf import billing_settings

    give_up = int(billing_settings.PAYMENT_POLL_GIVE_UP_SECONDS or 0)
    if give_up:
        return min(RESUBMIT_WINDOW, timedelta(seconds=give_up))
    return RESUBMIT_WINDOW


def _past_bound(payment) -> bool:
    """The intent's bound has passed (read from the row: a caller's copy may
    be older than the check it follows)."""
    from .models import Payment

    return Payment.objects.filter(
        pk=payment.pk, created_at__lt=timezone.now() - _intent_bound()).exists()


def _claim_submit(payment) -> bool:
    """Take *payment* to the provider: True for exactly one caller at a time.

    One conditional UPDATE, no lock held afterwards: it moves
    ``next_check_at`` one lease ahead only when nobody holds the lease.
    The creating call holds it from its INSERT; the polling job, a replay
    and the expiry at the bound take it here. An intent under review is
    not taken, unless the review is the informational ``desk_changed``.
    Taking it ends an earlier mismatch's evidence (``desk_changed_at``): the
    callers take it only after the desk matched, to send a re-submit
    through it. Nothing is taken past the intent's bound (the caller's own
    check of the bound may be seconds old), so every lease ends by the
    bound plus one lease and the expiry can rely on it.
    """
    from django.db.models import Q

    from .models import Payment

    now = timezone.now()
    return bool(
        Payment.objects.filter(_submittable(), pk=payment.pk, status="created",
                               provider_ref="", poll_gave_up_at__isnull=True,
                               created_at__gte=now - _intent_bound())
        .filter(Q(next_check_at__isnull=True) | Q(next_check_at__lte=now))
        .update(next_check_at=now + timedelta(seconds=_poll_first()), desk_changed_at=None,
                updated_at=now)
    )


def _desk_changed(payment, merchant: Optional[Merchant]) -> bool:
    """The live *merchant* is not the desk *payment* was created through.

    No usable merchant (the resolver answered ``None``, or an invalid one)
    is the same condition for a payment that recorded its desk, and so is a
    live merchant that names no desk.

    A payment that recorded no desk (written before a host supplied
    ``desk_ref``) is not stranded: no desk comparison. An intent (nothing
    at the provider yet) is also compared on what decides where a submit
    lands: provider, account, test flag. A payment the provider answered
    has its account checked on the measured object
    (``recipient_mismatch``). A host that names no desk and swaps
    credentials under the same account id cannot be told apart.
    """
    if merchant is None:
        return bool(payment.desk_ref)
    desks_differ = bool(payment.desk_ref and payment.desk_ref != merchant.desk_ref)
    if _is_intent(payment):
        live = (merchant.provider, merchant.account_id, bool(merchant.test))
        return desks_differ or live != (payment.provider, payment.merchant_account_id,
                                        bool(payment.test))
    return desks_differ


def _desk_grace() -> timedelta:
    from .conf import billing_settings

    return timedelta(seconds=max(0, int(billing_settings.PAYMENT_DESK_CHANGE_GRACE_SECONDS or 0)))


def _desk_mismatch(payment_id, source: str) -> str:
    """The live merchant differs from the payment's desk: ask nobody now.

    A row billing still measures (open, or a late row) keeps its normal
    backoff and give-up horizon, with the evidence in ``desk_changed_at``
    (kept until the payment is measured through its desk) and the
    informational marker ``last_error = "desk_changed"``. On an intent the
    mismatch is recorded only when it holds back a due re-submit (or a
    callback). A mismatch episode older than
    ``PAYMENT_DESK_CHANGE_GRACE_SECONDS`` flags the row ``needs_review`` /
    ``desk_changed`` (information, once per episode; the fact at most once
    per payment per ``DESK_NOTIFY_INTERVAL``). Its polling stopping while it
    carries the evidence: ``desk_unreachable``.

    A row in a final state is flagged or stamped only through a provider
    callback, which says the provider has something to tell: the row is
    scheduled for one re-measurement once the desk matches (no flag, no
    fact); not measured by the give-up horizon counted from that callback,
    it is ``desk_unreachable``. An expired intent named by a callback has no
    ``provider_ref`` to measure later: ``desk_unreachable`` at once.

    An intent past its bound has one end, the expiry: the mismatch met now
    is recorded as evidence and the intent expires (``desk_unreachable``).
    """
    from .models import Payment

    now = timezone.now()
    if Payment.objects.filter(pk=payment_id, status="created", provider_ref="",
                              created_at__lt=now - _intent_bound()).exists():
        Payment.objects.filter(pk=payment_id, status="created", provider_ref="",
                               desk_changed_at__isnull=True).update(desk_changed_at=now)
        _expire_unconfirmed(payment_id, source)
        return REVIEW_DESK_CHANGED
    with transaction.atomic():
        payment = Payment.objects.select_for_update().get(pk=payment_id)
        now = timezone.now()
        events = []
        if payment.status in _OPEN or _late_row(payment):
            due = payment.next_check_at is None or payment.next_check_at <= now
            if (_is_intent(payment) and not due and source != SOURCE_CALLBACK
                    and payment.desk_changed_at is None):
                return REVIEW_DESK_CHANGED          # no re-submit was held back
            if payment.desk_changed_at is None or payment.last_error != REVIEW_DESK_CHANGED:
                # A new episode (the marker only times the informational
                # grace; the evidence is the non-empty stamp itself).
                payment.desk_changed_at = now
            payment.last_error = REVIEW_DESK_CHANGED
            if now - payment.desk_changed_at >= _desk_grace() and not payment.status_changes.filter(
                    reason=REVIEW_DESK_CHANGED, created_at__gte=payment.desk_changed_at).exists():
                _flag_review(payment, REVIEW_DESK_CHANGED, source, "", payment.status)
                if (payment.desk_notified_at is None
                        or now - payment.desk_notified_at >= DESK_NOTIFY_INTERVAL):
                    payment.desk_notified_at = now
                    events.append(_review_event(REVIEW_DESK_CHANGED))
            events += _poll_stop_events(payment, _schedule_next_check(payment, now), source)
        elif _remeasure(payment):
            if payment.next_check_at > now:
                return REVIEW_DESK_CHANGED          # already scheduled
            events += _poll_stop_events(payment, _schedule_next_check(payment, now), source)
        elif source != SOURCE_CALLBACK:
            return REVIEW_DESK_CHANGED
        elif payment.provider_ref:
            payment.desk_changed_at = now
            payment.next_check_at = now
            payment.last_error = REVIEW_DESK_CHANGED
            payment.check_attempts = 0
            payment.poll_tail_at = None
            _schedule_next_check(payment, now)
        else:
            if _flag_review(payment, REVIEW_DESK_UNREACHABLE, source, "", payment.status):
                events.append(_review_event(REVIEW_DESK_UNREACHABLE))
        payment.save()
        _emit_facts(payment, events)
    return REVIEW_DESK_CHANGED


def _remeasure(payment) -> bool:
    """A row in a final state that a callback during a mismatch scheduled
    for one re-measurement through its desk (a stamp without a schedule,
    as an older worker may leave it, is not one)."""
    return bool(payment.status in _TERMINALS and not _late_row(payment)
                and payment.desk_changed_at is not None
                and payment.next_check_at is not None)


def _desk_matches(payment, source: str) -> None:
    """The desk matches (again). After a mismatch: drop the marker, clear a
    ``desk_changed`` flag that no higher reason replaced (recorded as
    ``desk_matched``), and make the row due at once — the mismatch's
    schedule is not a lease. The evidence (``desk_changed_at``) stays: a
    match is not a measurement.
    """
    from django.db.models import Q

    from .models import Payment

    with transaction.atomic():
        row = (Payment.objects.select_for_update()
               .filter(Q(last_error=REVIEW_DESK_CHANGED)
                       | Q(needs_review=True, review_reason=REVIEW_DESK_CHANGED),
                       pk=payment.pk).first())
        if row is None:
            return
        now = timezone.now()
        if row.last_error == REVIEW_DESK_CHANGED:
            row.last_error = ""
            if row.next_check_at is not None:
                row.next_check_at = min(row.next_check_at, now)
        events = []
        if row.needs_review and row.review_reason == REVIEW_DESK_CHANGED:
            row.needs_review = False
            row.review_reason = ""
            _record_change(row, row.status, row.status, False, DESK_MATCHED, source, "")
            events.append(_cleared_event(REVIEW_DESK_CHANGED, CLEARED_BY_DESK_MATCHED))
        row.save(update_fields=["last_error", "next_check_at", "needs_review",
                                "review_reason", "updated_at"])
        _emit_facts(row, events)


def _check_desk(payment) -> str:
    """A due row waiting for its desk: compare again, ask nobody.

    ``desk_changed`` while it still differs; ``released`` when it matches
    (the row is due again and asked like any other); an intent past its
    bound expires.
    """
    if _is_intent(payment) and timezone.now() - payment.created_at > _intent_bound():
        return _expire_unconfirmed(payment.id, SOURCE_POLL)
    merchant = resolve_merchant(payment.scope_key)
    if _desk_changed(payment, merchant):
        return _desk_mismatch(payment.id, SOURCE_POLL)
    if merchant is None:
        raise ProviderUnavailable("no merchant for the payment's scope")
    _desk_matches(payment, SOURCE_POLL)
    return "released"


def _flag_payment_review(payment_id, reason: str, source: str) -> None:
    """Raise *reason* on a payment on behalf of one of its refunds. A reason
    the payment already shows raised in this episode is not recorded again
    (a refund's tail looks would otherwise add a history row each)."""
    from .models import Payment

    with transaction.atomic():
        payment = Payment.objects.select_for_update().get(pk=payment_id)
        if payment.needs_review and _raised_before(payment, reason):
            return
        new = _flag_review(payment, reason, source, "", payment.status)
        payment.save(update_fields=["needs_review", "review_reason", "updated_at"])
        if new:
            _emit_facts(payment, [_review_event(reason)])


def _refuse_refund_for_desk():
    raise PaymentError(409, "error.409.payments_unavailable", REVIEW_DESK_CHANGED,
                       data={"reason": REVIEW_DESK_CHANGED})


def _submittable():
    """Rows a submit or the expiry may take: not under review, except for the
    informational ``desk_changed`` flag."""
    from django.db.models import Q

    return Q(needs_review=False) | Q(review_reason=REVIEW_DESK_CHANGED)


def _expire_unconfirmed(payment_id, source: str) -> str:
    """Expire an intent past the bound, unless a submit holds its lease.

    The same conditional UPDATE as :func:`_claim_submit` takes the lease
    first, so an expiry and an in-flight submit never both proceed. The
    row is taken by its state and its bound only: whatever review flag it
    carries, and once no lease can still be running (a submit is claimed
    before the bound and holds the lease for ``PAYMENT_POLL_FIRST_SECONDS``),
    whatever its schedule. An intent whose re-submit the provider rejected
    (``poll_gave_up_at``) is not expired: the provider may hold its object.
    """
    from django.db.models import Q

    from .models import Payment

    now = timezone.now()
    lease = timedelta(seconds=_poll_first())
    claimed = (
        Payment.objects.filter(pk=payment_id, status="created", provider_ref="",
                               poll_gave_up_at__isnull=True,
                               created_at__lt=now - _intent_bound())
        .filter(Q(next_check_at__isnull=True) | Q(next_check_at__lte=now)
                | Q(created_at__lt=now - _intent_bound() - lease))
        .update(next_check_at=now + lease, updated_at=now)
    )
    if not claimed:
        return "in_progress"
    return _fail_unsubmitted(payment_id, REASON_PROVIDER_UNCONFIRMED, target="expired",
                             source=source)


def _release_submit(payment, message: str) -> None:
    """Give the lease back after a provider call that did not answer, so the
    client's retry (or the next poll) asks again at once."""
    from .models import Payment

    now = timezone.now()
    fields = {"next_check_at": now, "updated_at": now}
    if message:
        fields["last_error"] = message[:255]
    Payment.objects.filter(pk=payment.pk, status="created", provider_ref="").update(**fields)


def _submit(payment, merchant: Merchant) -> None:
    """Ask the provider to create *payment* (idempotent on the payment id).

    ``ProviderUnavailable`` leaves the payment ``created`` with
    ``last_error`` and is re-raised as a 502: the client retries with the
    same key, or the polling job does. ``ProviderRejected`` of the first
    submit is the provider's measured refusal: the payment fails. Rejecting a
    re-submit (an earlier submit went unanswered) says nothing about the
    object that submit may have made: ``resubmit_rejected``, the intent stays.
    """
    provider = get_reference_provider(payment.provider)
    request = ProviderPaymentRequest(
        payment_id=str(payment.id),
        idempotence_key=str(payment.id),
        amount_minor=payment.amount_minor,
        currency=payment.currency,
        method=payment.method,
        description=payment.description[:128],
        return_url=payment.return_url,
        confirmation=str((payment.confirmation or {}).get("type") or "redirect"),
        metadata={"payment_id": str(payment.id)},
    )
    try:
        snapshot = provider.create_payment(merchant=merchant, request=request)
    except (ProviderUnavailable, ProviderNotConfiguredError) as exc:
        _release_submit(payment, str(exc))
        _journal(payment.provider, payment, "", "create", SOURCE_CREATE, None, False,
                 "error", str(exc))
        raise PaymentError(502, "error.502.payment_provider_unavailable") from exc
    except ProviderRejected as exc:
        resubmit = _was_submitted(payment)
        _journal(payment.provider, payment, "", "create", SOURCE_CREATE, None, True,
                 "rejected", exc.code)
        if resubmit:
            _flag_resubmit_rejected(payment.id, exc.code)
        else:
            _fail_unsubmitted(payment.id, f"provider_rejected:{exc.code}"[:64])
        return
    except ReferencePaymentsUnsupported as exc:
        _release_submit(payment, str(exc))
        raise PaymentError(502, "error.502.payment_provider_unavailable") from exc
    _journal(payment.provider, payment, snapshot.provider_ref, "create", SOURCE_CREATE,
             None, True, "accepted", "", snapshot.provider_status)
    try:
        apply_snapshot(payment.id, snapshot, source=SOURCE_CREATE, merchant=merchant)
    except PaymentBusy as exc:
        # The answer is not tied yet; the intent stays as it is, its lease let
        # go: the next resume or poll re-sends with the same key and the
        # provider answers with this same object. Journalled as an error, so
        # that send counts as a re-submit: a rejection of it keeps the intent
        # (resubmit_rejected) instead of failing a payment whose object exists.
        _journal(payment.provider, payment, snapshot.provider_ref, "create", SOURCE_CREATE,
                 None, True, "error", str(exc), snapshot.provider_status)
        _release_submit(payment, str(exc))


def _was_submitted(payment) -> bool:
    """An earlier submit of this intent went unanswered (journaled as an
    error, or rescheduled by the polling job): this one is a re-submit."""
    from .models import Payment, PaymentProviderEvent

    attempts = Payment.objects.filter(pk=payment.pk).values_list(
        "check_attempts", flat=True).first()
    return bool(attempts) or PaymentProviderEvent.objects.filter(
        payment_id=payment.pk, event_type="create", outcome="error").exists()


def _flag_resubmit_rejected(payment_id, code: str) -> None:
    """The provider rejected a re-submit: keep the intent (not failed, not
    expired, not re-sent), record the evidence and flag it for a person."""
    from .models import Payment

    with transaction.atomic():
        payment = Payment.objects.select_for_update().get(pk=payment_id)
        if not _is_intent(payment):
            return
        logger.error(
            "billing: the provider rejected a re-submit of payment %s (%s); its first "
            "submit may have created an object — check it at the provider", payment.id, code)
        payment.poll_gave_up_at = payment.poll_gave_up_at or timezone.now()
        payment.next_check_at = None
        new = _flag_review(payment, REVIEW_RESUBMIT_REJECTED, SOURCE_CREATE,
                           f"provider_rejected:{code}"[:64], payment.status)
        payment.save()
        if new:
            _emit_facts(payment, [_review_event(REVIEW_RESUBMIT_REJECTED)])


def _fail_unsubmitted(payment_id, reason: str, *, target: str = "failed",
                      source: str = SOURCE_CREATE) -> str:
    """End an intent the provider refused (``failed``) or never confirmed
    (``expired``). A row a callback has meanwhile tied to a provider object
    is left to the state machine."""
    from .models import Payment

    with transaction.atomic():
        payment = Payment.objects.select_for_update().get(pk=payment_id)
        if not _is_intent(payment):
            return "duplicate"
        _transition(payment, target, source, "", reason)
        events = [EVENT_FAILED]
        if target == "expired" and payment.desk_changed_at is not None:
            # A mismatch held back a re-submit and none was sent through the
            # matching desk since: the provider may hold an object made
            # before, under the other desk. The evidence stays with the row.
            if _flag_review(payment, REVIEW_DESK_UNREACHABLE, source, "", target):
                events.append(_review_event(REVIEW_DESK_UNREACHABLE))
        payment.save()
        _emit_facts(payment, events)
    return "applied"


def _note_error(payment, message: str) -> None:
    from .models import Payment

    Payment.objects.filter(pk=payment.pk).update(
        last_error=message[:255], updated_at=timezone.now()
    )


# ─── The state machine ───────────────────────────────────────────────

_OPEN = ("created", "pending")
_FAILED_TERMINALS = ("failed", "cancelled", "expired")
_TERMINALS = ("succeeded",) + _FAILED_TERMINALS

#: Allowed forward transitions. Anything else is either stale (an open
#: status after a terminal one) or a contradiction (see apply_snapshot).
ALLOWED_TRANSITIONS = {
    "created": {"pending", "succeeded", "failed", "cancelled", "expired"},
    "pending": {"succeeded", "failed", "cancelled", "expired"},
    "succeeded": set(),
    "failed": set(),
    "cancelled": set(),
    "expired": set(),
}


def _record_change(payment, from_status, to_status, applied, reason, source, provider_status,
                   *, actor: str = "", note: str = ""):
    from .models import PaymentStatusChange

    PaymentStatusChange.objects.create(
        payment=payment,
        from_status=from_status,
        to_status=to_status,
        applied=applied,
        reason=reason[:64],
        source=source,
        provider_status=provider_status or "",
        actor=actor[:64],
        note=note[:255],
    )


def _episode_changes(payment):
    """The payment's history since a person last resolved its review: a
    reason recorded before that resolution starts a new episode."""
    rows = payment.status_changes.all()
    resolved = (rows.filter(reason=OPERATOR_RESOLVED).order_by("-id")
                .values_list("id", flat=True).first())
    return rows if resolved is None else rows.filter(id__gt=resolved)


def _transition(payment, target: str, source: str, provider_status: str, reason: str = "") -> None:
    now = timezone.now()
    _record_change(payment, payment.status, target, True, reason, source, provider_status)
    payment.status = target
    payment.status_reason = reason[:64]
    if target in _TERMINALS:
        payment.finished_at = payment.finished_at or now
        payment.next_check_at = None
    if target in _FAILED_TERMINALS:
        _release_claims(payment)
    if target == "succeeded":
        payment.succeeded_at = payment.succeeded_at or now


def _flag_review(payment, reason: str, source: str, provider_status: str, target: str) -> bool:
    """Record *reason* and raise the review flag (:func:`_take_review`).

    True when the payment never had *reason* before (since a person last
    resolved its review): each distinct reason emits its fact once per
    episode.
    """
    new = not _raised_before(payment, reason)
    _record_change(payment, payment.status, target, False, reason, source, provider_status)
    _take_review(payment, reason)
    return new


def _raised_before(payment, reason: str) -> bool:
    """*reason* was recorded in the current episode: since a person last
    resolved the review and, for a reason a measurement clears, since that
    measurement."""
    earlier = _episode_changes(payment).filter(reason=reason)
    ended_by = {REVIEW_DESK_UNREACHABLE: DESK_MEASURED, REVIEW_POLL_GAVE_UP: POLL_MEASURED,
                REVIEW_RESUBMIT_REJECTED: POLL_MEASURED}.get(reason)
    if ended_by:
        measured = (payment.status_changes.filter(reason=ended_by)
                    .order_by("-id").values_list("id", flat=True).first())
        if measured is not None:
            earlier = earlier.filter(id__gt=measured)
    return earlier.exists()


def _review_rank(reason: str) -> int:
    """Position in ``REVIEW_PRECEDENCE``; an unknown reason ranks above all."""
    try:
        return REVIEW_PRECEDENCE.index(reason)
    except ValueError:
        return -1


def _take_review(payment, reason: str) -> None:
    """Raise the flag; the row shows *reason* unless it holds a higher one."""
    if (not payment.needs_review or not payment.review_reason
            or _review_rank(reason) < _review_rank(payment.review_reason)):
        payment.review_reason = reason[:64]
    payment.needs_review = True


def _review_event(reason: str) -> tuple:
    """A ``payment.needs_review`` fact that carries the reason raising it."""
    return (EVENT_NEEDS_REVIEW, reason)


def _cleared_event(reason: str, cleared_by: str, *, actor: str = "", note: str = "") -> tuple:
    """A ``payment.review_cleared`` fact: *reason* left the row's review slot."""
    extra = {"cleared_reason": reason, "cleared_by": cleared_by}
    if cleared_by == CLEARED_BY_OPERATOR:
        extra.update({"actor": actor, "note": note})
    return (EVENT_REVIEW_CLEARED, None, extra)


def _answer_cleared(reason: str, by: Optional[tuple]) -> tuple:
    """The fact of *reason* cleared by an answer: a measurement, or the
    outcome a person recorded (*by* = ``(actor, note)``)."""
    if by is None:
        return _cleared_event(reason, CLEARED_BY_MEASUREMENT)
    return _cleared_event(reason, CLEARED_BY_OPERATOR, actor=by[0][:64], note=by[1][:255])


def _emit_facts(payment, events) -> None:
    for event in events:
        name, reason, extra = (tuple(event) + (None, None))[:3] if isinstance(event, tuple) \
            else (event, None, None)
        body = _payload(payment, review_reason=reason)
        body.update(extra or {})
        emit(name, body, key=str(payment.id))


def _mismatch(payment, snapshot: ProviderPayment) -> str:
    """The first way the measured object disagrees with the payment, or ``""``.

    ``None`` amount (the provider did not say) is a disagreement: a money
    decision is taken only on a measured number.
    """
    if snapshot.amount_minor is None or snapshot.amount_minor != payment.amount_minor:
        return REVIEW_AMOUNT_MISMATCH
    if (snapshot.currency or "").upper() != payment.currency:
        return REVIEW_CURRENCY_MISMATCH
    if payment.merchant_account_id and snapshot.account_id and (
        str(snapshot.account_id) != payment.merchant_account_id
    ):
        return REVIEW_RECIPIENT_MISMATCH
    return ""


def _repeat_reference(payment) -> bool:
    from .models import Payment, PaymentItem

    for item in payment.items.all():
        if allows_repeat_payments(item.reference_type):
            continue
        clash = PaymentItem.objects.filter(
            reference_type=item.reference_type,
            reference_key=item.reference_key,
            payment__status="succeeded",
        ).exclude(payment=payment).exclude(
            payment__in=Payment.objects.filter(refunded_minor__gte=F("amount_minor"))
        )
        if clash.exists():
            return True
    return False


def _lock_reference_peers(payment_id) -> None:
    """Lock every payment sharing a reference with *payment_id*, in pk order.

    Two payments for one reference that succeed at the same moment must not
    both find "not paid yet" (``_repeat_reference``) before either commits.
    Taking the whole group's row locks first, always in the same order,
    serialises them without a deadlock.
    """
    from django.db.models import Q

    from .models import Payment, PaymentItem

    pairs = list(PaymentItem.objects.filter(payment_id=payment_id)
                 .values_list("reference_type", "reference_key"))
    if not pairs:
        return
    match = Q()
    for ref_type, ref_key in pairs:
        match |= Q(reference_type=ref_type, reference_key=ref_key)
    ids = set(PaymentItem.objects.filter(match).values_list("payment_id", flat=True))
    list(Payment.objects.select_for_update().filter(pk__in=ids).order_by("pk")
         .values_list("pk", flat=True))


def apply_snapshot(payment_id, snapshot: ProviderPayment, *, source: str,
                   merchant: Optional[Merchant] = None, operator: Optional[tuple] = None) -> str:
    """Apply one MEASURED provider object to the payment. Returns the outcome.

    Outcomes: ``applied`` (status moved), ``duplicate`` (same status),
    ``stale`` (an open status after a terminal one — reordering), ``review``
    (a contradiction raised the review flag), ``conflict`` (a second
    failure-kind terminal; recorded, not applied), ``capture`` (the
    provider holds the money and the policy asks to capture), ``rejected``
    (the object is not this payment's). With *operator* (``(actor, note)``,
    from :func:`attach_provider_object`) the payment must still be open and
    without a provider object under the lock (else ``not_open`` /
    ``has_provider_object``, nothing applied), a review the object settles
    clears as ``operator``, and an ``operator_attached`` history row is
    written in the same transaction.

    A transaction Postgres picks as a deadlock victim (or whose lock wait
    times out) is rolled back whole and run once more; a second loss is
    :class:`PaymentBusy`, nothing written.
    """
    outcome = _with_lock_retry(
        f"applying the provider's answer to payment {payment_id}",
        lambda: _apply_snapshot_once(payment_id, snapshot, source, operator))
    if outcome == "capture":
        return _capture(payment_id, snapshot, merchant)
    return outcome


def _apply_snapshot_once(payment_id, snapshot: ProviderPayment, source: str,
                         operator: Optional[tuple]) -> str:
    from .models import Payment

    with transaction.atomic():
        if snapshot.status == "succeeded":
            _lock_reference_peers(payment_id)
        payment = Payment.objects.select_for_update().get(pk=payment_id)
        if operator is not None:
            if payment.status not in _OPEN:
                return "not_open"
            if payment.provider_ref:
                return "has_provider_object"
        before = payment.status
        if snapshot.payment_id and snapshot.payment_id != str(payment.id):
            return "rejected"
        if payment.provider_ref and snapshot.provider_ref and payment.provider_ref != snapshot.provider_ref:
            return "rejected"
        tied = False
        if not payment.provider_ref and snapshot.provider_ref:
            # Only the create's own answer, or an object whose metadata names
            # this payment, may become its provider object: anything else
            # visible at the same account is somebody else's money.
            if source != SOURCE_CREATE and snapshot.payment_id != str(payment.id):
                return "rejected"
            payment.provider_ref = snapshot.provider_ref
            tied = True
        # Measured through the desk: the payment's own evidence ends here.
        payment.desk_changed_at = None
        now = timezone.now()
        cleared = []
        if payment.needs_review and payment.review_reason == REVIEW_DESK_UNREACHABLE \
                and not _desk_owners_remain(payment):
            cleared.append(_clear_desk_unreachable(payment, source))
        if payment.needs_review and payment.review_reason == REVIEW_DESK_CHANGED:
            payment.needs_review = False
            payment.review_reason = ""
            _record_change(payment, payment.status, payment.status, False, DESK_MATCHED, source, "")
            cleared.append(_cleared_event(REVIEW_DESK_CHANGED, CLEARED_BY_MEASUREMENT))
        payment.provider_status = snapshot.provider_status or payment.provider_status
        payment.provider_amount_minor = snapshot.amount_minor
        payment.provider_currency = (snapshot.currency or "").upper()[:3]
        # The provider's word on test money is a measurement; the merchant's
        # ``test`` flag is only what the host configured.
        payment.test = bool(payment.test or snapshot.test)
        payment.last_checked_at = now
        payment.last_error = ""
        if snapshot.confirmation and not (payment.confirmation or {}).get("url") and not (
            payment.confirmation or {}
        ).get("qr_payload"):
            payment.confirmation = dict(snapshot.confirmation)
        if snapshot.expires_at:
            from django.utils.dateparse import parse_datetime

            payment.provider_expires_at = parse_datetime(snapshot.expires_at) or payment.provider_expires_at
        outcome, events = _decide(payment, snapshot, source)
        if payment.poll_gave_up_at is not None and (tied or snapshot.status not in _OPEN):
            # What billing stopped measuring is measured now: a final object,
            # or the object a rejected re-submit left unknown.
            payment.poll_gave_up_at = None
        if payment.status in _OPEN or (_late_row(payment) and snapshot.status in _OPEN):
            # A late row is polled until its provider object is final, or
            # the end of the tail counted from when it turned up.
            events += _poll_stop_events(payment, _schedule_next_check(payment, now), source)
        else:
            payment.next_check_at = None
        cleared += _clear_stop_review(payment, source, by=operator)
        if operator is not None:
            _record_change(payment, before, payment.status, False, OPERATOR_ATTACHED, source,
                           snapshot.provider_status, actor=operator[0], note=operator[1])
        payment.save()
        _emit_facts(payment, cleared + events)
    return outcome


def _desk_owners_remain(payment, *, besides=None) -> bool:
    """Something still owes the payment's ``desk_unreachable``: the payment
    itself carries desk evidence, or a pending refund (other than
    *besides*, the one being measured) does."""
    from .models import PaymentRefund, RefundStatus

    if payment.desk_changed_at is not None:
        return True
    return (PaymentRefund.objects.filter(
        payment_id=payment.pk, status=RefundStatus.PENDING, desk_changed_at__isnull=False)
        .exclude(pk=besides).exists())


def _clear_desk_unreachable(payment, source: str, by: Optional[tuple] = None) -> tuple:
    """The payment is measured through its desk: what ``desk_unreachable``
    could not see is seen now. The slot falls back to a late reason the row
    recorded in this episode, otherwise the review ends; the measured result
    then applies by the usual rules. Returns the ``payment.review_cleared``
    fact to emit (*by*: see :func:`_answer_cleared`)."""
    _record_change(payment, payment.status, payment.status, False, DESK_MEASURED, source, "")
    _fall_back(payment)
    return _answer_cleared(REVIEW_DESK_UNREACHABLE, by)


def _fall_back(payment) -> None:
    """A reason left the slot: show the highest reason the row still holds
    in this episode — a stop still owed by some object (``poll_gave_up``,
    ``resubmit_rejected``), else a late reason — or end the review."""
    held = set(_episode_changes(payment).filter(
        reason__in=(REVIEW_LATE_SUCCESS, REVIEW_LATE_SUBMIT)).values_list("reason", flat=True))
    if _stop_owners_remain(payment):
        rows = _episode_changes(payment).filter(reason__in=_STOP_REASONS)
        measured = (payment.status_changes.filter(reason=POLL_MEASURED)
                    .order_by("-id").values_list("id", flat=True).first())
        if measured is not None:
            rows = rows.filter(id__gt=measured)
        held |= set(rows.values_list("reason", flat=True))
    for reason in REVIEW_PRECEDENCE:
        if reason in held:
            payment.needs_review = True
            payment.review_reason = reason
            return
    payment.needs_review = False
    payment.review_reason = ""


def _stop_owners_remain(payment, *, besides=None) -> bool:
    """Something still owes the payment's ``poll_gave_up`` /
    ``resubmit_rejected``: the payment carries ``poll_gave_up_at``, or a
    pending refund (other than *besides*) stopped after the payment's review
    was last resolved by a person."""
    from .models import PaymentRefund, RefundStatus

    if payment.poll_gave_up_at is not None:
        return True
    refunds = (PaymentRefund.objects.filter(payment_id=payment.pk, status=RefundStatus.PENDING,
                                            poll_gave_up_at__isnull=False).exclude(pk=besides))
    resolved = (payment.status_changes.filter(reason=OPERATOR_RESOLVED).order_by("-id")
                .values_list("created_at", flat=True).first())
    if resolved is not None:
        refunds = refunds.filter(poll_gave_up_at__gt=resolved)
    return refunds.exists()


def _clear_stop_review(payment, source: str, *, besides=None, by: Optional[tuple] = None) -> list:
    """The slot shows a stop reason and no object owes it any more (the
    measurement that just ran, or the outcome a person recorded, found what
    billing had stopped measuring): clear it (history ``poll_measured``).
    Returns the facts to emit."""
    if not (payment.needs_review and payment.review_reason in _STOP_REASONS):
        return []
    if _stop_owners_remain(payment, besides=besides):
        return []
    reason = payment.review_reason
    _record_change(payment, payment.status, payment.status, False, POLL_MEASURED, source, "")
    payment.needs_review = False
    payment.review_reason = ""
    _fall_back(payment)
    return [_answer_cleared(reason, by)]


def _decide(payment, snapshot: ProviderPayment, source: str) -> tuple[str, list]:
    current = payment.status
    target = snapshot.status
    pstatus = snapshot.provider_status

    if current in _OPEN:
        if snapshot.awaiting_capture:
            return _decide_held(payment, snapshot, source)
        if target in _OPEN:
            if current == "created" and target == "pending":
                _transition(payment, "pending", source, pstatus)
                return "applied", []
            if target == current:
                return "duplicate", []
            _record_change(payment, current, target, False, "stale", source, pstatus)
            return "stale", []
        if target == "succeeded":
            _transition(payment, "succeeded", source, pstatus)
            reason = _mismatch(payment, snapshot)
            if not reason and _repeat_reference(payment):
                reason = REVIEW_REPEAT_REFERENCE
            if reason:
                _flag_review(payment, reason, source, pstatus, target)
                return "review", [_review_event(reason)]
            return "applied", [EVENT_COMPLETED]
        _transition(payment, target, source, pstatus, snapshot.reason)
        return "applied", [EVENT_FAILED]

    if current == "succeeded":
        if target == "succeeded":
            reason = _mismatch(payment, snapshot)
            if reason and _flag_review(payment, reason, source, pstatus, target):
                return "review", [_review_event(reason)]
            return "duplicate", []
        if target in _OPEN:
            _record_change(payment, current, target, False, "stale", source, pstatus)
            return "stale", []
        if _flag_review(payment, REVIEW_STATUS_AFTER_SUCCESS, source, pstatus, target):
            return "review", [_review_event(REVIEW_STATUS_AFTER_SUCCESS)]
        return "review", []

    # current is failed / cancelled / expired
    late = _late_row(payment)
    if late and target != "succeeded":
        if not payment.status_changes.filter(reason=REVIEW_LATE_SUBMIT).exists():
            _flag_review(payment, REVIEW_LATE_SUBMIT, source, pstatus, target)
            return "review", [_review_event(REVIEW_LATE_SUBMIT)]
        if target in _OPEN:
            return "duplicate", []
    if target == current:
        return "duplicate", []
    if target in _OPEN:
        _record_change(payment, current, target, False, "stale", source, pstatus)
        return "stale", []
    if target == "succeeded":
        # Money arrived after we said it would not. The provider measured it,
        # so the status follows the money; the reference owner does NOT get
        # a payment.completed for it — a person decides (the reference may
        # have been paid another way in between).
        events = []
        if not payment.status_changes.filter(reason=REVIEW_LATE_SUCCESS).exists():
            events.append(_review_event(REVIEW_LATE_SUCCESS))
        _record_change(payment, current, target, True, REVIEW_LATE_SUCCESS, source, pstatus)
        payment.status = "succeeded"
        payment.succeeded_at = timezone.now()
        payment.next_check_at = None
        _reclaim(payment)
        _take_review(payment, REVIEW_LATE_SUCCESS)
        mismatch = _mismatch(payment, snapshot)
        if mismatch and _flag_review(payment, mismatch, source, pstatus, target):
            events.append(_review_event(mismatch))
        return "review", events
    _record_change(payment, current, target, False, "terminal_conflict", source, pstatus)
    return "conflict", []


def _decide_held(payment, snapshot: ProviderPayment, source: str) -> tuple[str, list]:
    """The provider holds the money and waits for a capture."""
    from .conf import billing_settings

    pstatus = snapshot.provider_status
    if payment.status == "created":
        _transition(payment, "pending", source, pstatus)
    reason = _mismatch(payment, snapshot)
    if reason:
        if _flag_review(payment, REVIEW_HELD_MISMATCH, source, pstatus, "pending"):
            return "review", [_review_event(REVIEW_HELD_MISMATCH)]
        return "review", []
    policy = str(billing_settings.HELD_PAYMENT_POLICY or "capture")
    if policy == "capture":
        return "capture", []
    return "duplicate", []


def _capture(payment_id, snapshot: ProviderPayment, merchant: Optional[Merchant]) -> str:
    from .models import Payment

    _refuse_inside_transaction("apply_snapshot (capture)")
    payment = Payment.objects.get(pk=payment_id)
    if merchant is None:
        # The caller measured without handing over the merchant: the live
        # one must still be the payment's desk before money is moved.
        merchant = resolve_merchant(payment.scope_key)
        if _desk_changed(payment, merchant):
            return _desk_mismatch(payment.id, SOURCE_CAPTURE)
    if merchant is None:
        return "error"
    provider = get_reference_provider(payment.provider)
    try:
        captured = provider.capture_payment(
            merchant=merchant,
            provider_ref=payment.provider_ref,
            amount_minor=payment.amount_minor,
            currency=payment.currency,
            idempotence_key=f"{payment.id}.capture",
        )
    except (ProviderUnavailable, ProviderRejected, ReferencePaymentsUnsupported) as exc:
        _note_error(payment, f"capture: {exc}")
        _journal(payment.provider, payment, payment.provider_ref, "capture", SOURCE_CAPTURE,
                 None, False, "error", str(exc))
        return "error"
    _journal(payment.provider, payment, payment.provider_ref, "capture", SOURCE_CAPTURE,
             None, True, "accepted", "", captured.provider_status)
    if captured.awaiting_capture:
        return "duplicate"
    return apply_snapshot(payment_id, captured, source=SOURCE_CAPTURE, merchant=merchant)


def _poll_first() -> int:
    from .conf import billing_settings

    return max(1, int(billing_settings.PAYMENT_POLL_FIRST_SECONDS or 60))


def _late_row(payment) -> bool:
    """An intent expired as ``provider_unconfirmed`` whose provider object
    turned up afterwards: polled until that object is final."""
    return bool(payment.status == "expired" and payment.provider_ref
                and payment.status_reason == REASON_PROVIDER_UNCONFIRMED)


def _late_since(payment):
    """When the provider object of a late row turned up (its ``late_submit``
    record), or None for any other row."""
    if not _late_row(payment):
        return None
    first = payment.status_changes.filter(reason=REVIEW_LATE_SUBMIT).order_by("created_at").first()
    return first.created_at if first else None


def _tail_settings() -> tuple[int, int]:
    """``(interval, length)`` of the polling tail, in seconds."""
    from .conf import billing_settings

    interval = max(_poll_first(), int(billing_settings.PAYMENT_POLL_TAIL_INTERVAL_SECONDS or 0))
    return interval, max(0, int(billing_settings.PAYMENT_POLL_TAIL_SECONDS or 0))


def _schedule_next_check(payment, now) -> str:
    """Back off the next poll. ``PAYMENT_POLL_GIVE_UP_SECONDS`` after
    creation (for a late row after its object turned up, for a final row's
    re-measurement after the callback that scheduled it) the row enters the
    tail: asked every ``PAYMENT_POLL_TAIL_INTERVAL_SECONDS`` for
    ``PAYMENT_POLL_TAIL_SECONDS``, then no more (``poll_gave_up_at``). An
    intent is never stopped here (it expires at its bound). Returns
    ``"tail"`` when this call moved the row into the tail, ``"gave_up"``
    when it ended the tail, ``""`` otherwise; the caller raises the review
    (:func:`_poll_stop_events`)."""
    from .conf import billing_settings

    first = _poll_first()
    ceiling = max(first, int(billing_settings.PAYMENT_POLL_MAX_INTERVAL_SECONDS or 1800))
    give_up = int(billing_settings.PAYMENT_POLL_GIVE_UP_SECONDS or 0)
    if _is_intent(payment):
        if payment.poll_gave_up_at is not None:
            # A rejected re-submit: nothing billing can ask; a person decides.
            payment.next_check_at = None
            return ""
        # No give-up for an intent: it ends by the expiry, so its next check
        # is never later than its bound.
        payment.check_attempts += 1
        interval = min(ceiling, first * (2 ** min(payment.check_attempts, 20)))
        bound = payment.created_at + _intent_bound()
        payment.next_check_at = min(now + timedelta(seconds=interval), max(bound, now))
        return ""
    remeasure = _remeasure(payment)
    origin = _late_since(payment) or (payment.desk_changed_at if remeasure else None) \
        or payment.created_at
    past_horizon = bool(give_up and origin and now - origin > timedelta(seconds=give_up))
    if payment.poll_tail_at is None and not past_horizon:
        payment.check_attempts += 1
        interval = min(ceiling, first * (2 ** min(payment.check_attempts, 20)))
        payment.next_check_at = now + timedelta(seconds=interval)
        return ""
    tail_interval, tail_length = _tail_settings()
    if payment.poll_tail_at is None:
        payment.poll_tail_at = now
        entered = True
    else:
        entered = False
    if now - payment.poll_tail_at < timedelta(seconds=tail_length):
        if entered:
            logger.error(
                "billing: payment %s still %s after %ss; asked every %ss for %ss more, "
                "then it goes to review", payment.id, payment.status, give_up, tail_interval,
                tail_length,
            )
        payment.next_check_at = now + timedelta(seconds=tail_interval)
        return _ENTERED_TAIL if entered else ""
    stopped = payment.next_check_at is None
    payment.next_check_at = None
    if stopped and (payment.poll_gave_up_at is not None or _resolved_in_tail(payment)):
        # Recorded already, or a person ended that review: it stays stopped.
        # A row an older release stopped without a record is given up now.
        return ""
    logger.error(
        "billing: payment %s still %s without a final answer at the end of its polling "
        "tail; polling stops (needs_review: %s) — check it at the provider",
        payment.id, payment.status, REVIEW_POLL_GAVE_UP,
    )
    payment.poll_gave_up_at = payment.poll_gave_up_at or now
    return _GAVE_UP


def _resolved_in_tail(payment) -> bool:
    """A person resolved the payment's review after it entered its tail."""
    return bool(payment.poll_tail_at is not None and payment.status_changes.filter(
        reason=OPERATOR_RESOLVED, created_at__gte=payment.poll_tail_at).exists())


def _poll_stop_events(payment, stop: str, source: str) -> list:
    """Raise what a slowed or ended poll owes: ``desk_unreachable`` when the
    row carries desk evidence (at the horizon, as before the tail existed),
    ``poll_gave_up`` at the end of the tail. Returns the facts to emit."""
    events = []
    if stop and payment.desk_changed_at is not None:
        if _flag_review(payment, REVIEW_DESK_UNREACHABLE, source, "", payment.status):
            events.append(_review_event(REVIEW_DESK_UNREACHABLE))
    if stop == _GAVE_UP:
        if _flag_review(payment, REVIEW_POLL_GAVE_UP, source, "", payment.status):
            events.append(_review_event(REVIEW_POLL_GAVE_UP))
    return events


# ─── Facts ────────────────────────────────────────────────────────────


def funds_captured(payment) -> bool:
    """The provider was measured holding this payment's money as taken.

    Read from the recorded state, never guessed: ``status`` becomes
    ``succeeded`` only on a fetched provider success (a late one included),
    and it stays so when a later answer contradicts it
    (``status_after_success``) — that contradiction is for a person. Money
    held for a capture is not captured. Refunds are counted separately
    (``refunded_minor``).
    """
    return payment.status == "succeeded"


def _payload(payment, *, review_reason: Optional[str] = None) -> dict:
    items = []
    for item in payment.items.all().prefetch_related("facets"):
        items.append({
            "reference_type": item.reference_type,
            "reference_key": item.reference_key,
            "amount_minor": item.amount_minor,
            "amount": minor_to_decimal(item.amount_minor, payment.currency),
            "description": item.description,
            "facets": {f.key: f.value for f in item.facets.all()},
        })
    stamp = payment.succeeded_at or payment.finished_at or timezone.now()
    payload = {
        "payment_id": str(payment.id),
        "user_id": payment.payer_id,
        "scope_key": payment.scope_key,
        "status": payment.status,
        "amount_minor": payment.amount_minor,
        "amount_cents": payment.amount_minor,
        "amount": minor_to_decimal(payment.amount_minor, payment.currency),
        "currency": payment.currency,
        "method": payment.method,
        "provider": payment.provider,
        "provider_ref": payment.provider_ref,
        "items": items,
        "created_at": stamp.isoformat(),
        "test": payment.test,
        "simulated": payment.simulated,
        "recipient_name": payment.recipient_name,
        "desk_ref": payment.desk_ref,
        "funds_captured": funds_captured(payment),
    }
    if payment.status_reason:
        payload["reason"] = payment.status_reason
    if review_reason:
        payload["resolution"] = REVIEW_RESOLUTION.get(review_reason, RESOLUTION_MANUAL)
    if payment.needs_review or review_reason:
        payload["needs_review"] = True
        payload["review_reason"] = review_reason or payment.review_reason
        if payment.provider_amount_minor is not None:
            payload["provider_amount_minor"] = payment.provider_amount_minor
        if payment.provider_currency:
            payload["provider_currency"] = payment.provider_currency
    if len(items) == 1:
        # The single-reference shape other modules already read
        # (reference_type / reference_key / amount / provider_ref).
        payload["reference_type"] = items[0]["reference_type"]
        payload["reference_key"] = items[0]["reference_key"]
    return payload


# ─── Refresh, callbacks, polling ─────────────────────────────────────


def refresh_payment(payment, *, source: str = SOURCE_REFRESH) -> str:
    """Measure *payment* at its provider and apply the answer.

    An intent (the create never answered) is re-submitted with its key —
    which asks the provider for the object it may already hold — when
    nobody else is taking it there (``in_progress`` otherwise). Past the
    bound it expires as ``provider_unconfirmed`` unless a submit holds the
    lease; a provider object that turns up later still finds it by its id
    and raises ``needs_review`` (``late_success`` / ``late_submit``). While
    the live merchant is not the payment's desk, nothing is asked
    (``desk_changed``) and the payment is measured again later.
    Raises ``ProviderUnavailable`` when the provider cannot be asked, and
    :class:`ProviderCallInTransaction` inside a caller's transaction.
    """
    _refuse_inside_transaction("refresh_payment")
    if payment.status not in _OPEN:
        if not payment.provider_ref:
            return "duplicate"
    if not payment.provider_ref:
        if timezone.now() - payment.created_at > _intent_bound():
            # A re-submit now could open a second provider payment.
            return _expire_unconfirmed(payment.id, SOURCE_POLL)
    merchant = (resolve_merchant(payment.scope_key) if source == SOURCE_POLL
                else _caller_merchant(payment.scope_key))
    if _desk_changed(payment, merchant):
        return _desk_mismatch(payment.id, source)
    if merchant is None:
        raise ProviderUnavailable("no merchant for the payment's scope")
    _desk_matches(payment, source)
    if not payment.provider_ref:
        if not _claim_submit(payment):
            if _past_bound(payment):
                return _expire_unconfirmed(payment.id, SOURCE_POLL)
            return "in_progress"
        try:
            _submit(payment, merchant)
        except PaymentError as exc:
            raise ProviderUnavailable(exc.detail or exc.key) from exc
        return "submitted"
    return _measure(payment, merchant, source)[0]


def _measure(payment, merchant: Merchant, source: str) -> tuple[str, Optional[ProviderPayment]]:
    """Fetch the payment's provider object and apply it: ``(outcome,
    snapshot)``; the snapshot is None when the object was not this
    payment's."""
    provider = get_reference_provider(payment.provider)
    try:
        snapshot = provider.fetch_payment(merchant=merchant, provider_ref=payment.provider_ref)
    except (ProviderUnavailable, ProviderNotConfiguredError) as exc:
        _note_error(payment, f"fetch: {exc}")
        _journal(payment.provider, payment, payment.provider_ref, "fetch", source, None,
                 False, "error", str(exc))
        raise ProviderUnavailable(str(exc)) from exc
    outcome = apply_snapshot(payment.id, snapshot, source=source, merchant=merchant)
    _journal(payment.provider, payment, payment.provider_ref, "fetch", source, None, True,
             outcome[:16], "", snapshot.provider_status)
    if outcome == "rejected":
        # Not this payment's object: nothing applied, the schedule still runs
        # towards its horizon.
        _reschedule(payment)
        return outcome, None
    return outcome, snapshot


def _journal(provider, payment, provider_ref, event_type, source, source_ip, verified,
             outcome, reason, provider_status=""):
    from .models import PaymentProviderEvent

    try:
        PaymentProviderEvent.objects.create(
            provider=provider[:32],
            payment=payment,
            provider_ref=provider_ref or "",
            event_type=(event_type or "")[:255],
            source=source[:16],
            source_ip=source_ip or None,
            verified=verified,
            outcome=outcome[:16],
            reason=(reason or "")[:255],
            provider_status=provider_status or "",
        )
    except Exception:  # noqa: BLE001 — the journal must never fail the money path
        logger.exception("billing: could not journal a provider event")


def handle_callback(provider_name: str, *, body: bytes, headers: Mapping[str, str],
                    source_ip: Optional[str]) -> tuple[int, str]:
    """Process one provider callback. Returns ``(http_status, outcome)``.

    The callback only says WHICH payment to look at: the provider's
    transport check runs first (``verify_callback``), then the object is
    re-fetched with the scope merchant's credentials and that answer is
    applied. 200 tells the provider to stop; 403 = not from the provider;
    503 = ask again later (we could not measure). Refuses to run inside a
    caller's transaction (:class:`ProviderCallInTransaction`).
    """
    from .models import Payment

    _refuse_inside_transaction("handle_callback")

    try:
        provider = get_reference_provider(provider_name)
    except LookupError:
        return 404, "unknown_provider"
    verdict = provider.verify_callback(body=body, headers=headers, source_ip=source_ip)
    if not verdict.accepted:
        _journal(provider_name, None, verdict.provider_ref, verdict.event_type,
                 SOURCE_CALLBACK, source_ip, False, "rejected", verdict.reason)
        logger.warning("billing: %s callback rejected (%s) from %s",
                       provider_name, verdict.reason, source_ip)
        return 403, "rejected"
    if verdict.refund_ref:
        return _handle_refund_callback(provider_name, provider, verdict, source_ip)

    payment = None
    if verdict.provider_ref:
        payment = Payment.objects.filter(
            provider=provider_name, provider_ref=verdict.provider_ref
        ).first()
    if payment is None and verdict.payment_id:
        # Callback before the create call returned: the provider object
        # carries our id in its metadata. The re-fetch below must confirm it.
        try:
            payment = Payment.objects.filter(
                pk=verdict.payment_id, provider=provider_name, provider_ref=""
            ).first()
        except Exception:  # noqa: BLE001 — not a UUID: not ours
            payment = None
    if payment is None:
        _journal(provider_name, None, verdict.provider_ref, verdict.event_type,
                 SOURCE_CALLBACK, source_ip, True, "unmatched", "no payment")
        logger.info("billing: %s callback for unknown object %s",
                    provider_name, verdict.provider_ref)
        return 200, "unmatched"

    try:
        merchant = resolve_merchant(payment.scope_key)
    except Exception as exc:  # noqa: BLE001 — a failed lookup is transient: redelivered
        logger.exception("billing: merchant lookup failed for payment %s", payment.id)
        _journal(provider_name, payment, verdict.provider_ref, verdict.event_type,
                 SOURCE_CALLBACK, source_ip, True, "error", f"resolver: {type(exc).__name__}")
        return 503, "error"
    if _desk_changed(payment, merchant):
        # Asked again later (503): by then the desk may match.
        _journal(provider_name, payment, verdict.provider_ref, verdict.event_type,
                 SOURCE_CALLBACK, source_ip, True, "error", REVIEW_DESK_CHANGED)
        _desk_mismatch(payment.id, SOURCE_CALLBACK)
        return 503, "error"
    if merchant is None:
        _journal(provider_name, payment, verdict.provider_ref, verdict.event_type,
                 SOURCE_CALLBACK, source_ip, True, "error", "no merchant")
        return 503, "error"
    _desk_matches(payment, SOURCE_CALLBACK)
    try:
        snapshot = provider.fetch_payment(merchant=merchant, provider_ref=verdict.provider_ref)
    except (ProviderUnavailable, ProviderNotConfiguredError) as exc:
        _note_error(payment, f"fetch: {exc}")
        _journal(provider_name, payment, verdict.provider_ref, verdict.event_type,
                 SOURCE_CALLBACK, source_ip, True, "error", str(exc))
        return 503, "error"
    if snapshot.payment_id and snapshot.payment_id != str(payment.id):
        _journal(provider_name, payment, verdict.provider_ref, verdict.event_type,
                 SOURCE_CALLBACK, source_ip, True, "rejected", "metadata mismatch")
        return 200, "rejected"
    try:
        outcome = apply_snapshot(payment.id, snapshot, source=SOURCE_CALLBACK, merchant=merchant)
    except PaymentBusy as exc:
        # Nothing was written: asked again later (503), the provider redelivers.
        _journal(provider_name, payment, verdict.provider_ref, verdict.event_type,
                 SOURCE_CALLBACK, source_ip, True, "error", str(exc), snapshot.provider_status)
        return 503, "error"
    _journal(provider_name, payment, verdict.provider_ref, verdict.event_type,
             SOURCE_CALLBACK, source_ip, True, outcome[:16], "", snapshot.provider_status)
    return 200, outcome


def poll_payments(*, batch: Optional[int] = None, budget_seconds: Optional[float] = None) -> dict:
    """Re-measure open payments whose next check is due (lost callbacks).

    Two populations, both handled every run. Rows waiting for their desk
    (``last_error = "desk_changed"``) are compared first, oldest due first,
    up to ``DESK_SCAN_FACTOR`` times ``PAYMENT_POLL_BATCH``: those checks
    ask nobody and do not use the batch; a row whose desk matches again is
    released into the due set. Then up to ``PAYMENT_POLL_BATCH`` rows that
    reach the provider, released rows last (asked in this run only if the
    batch has room, otherwise in the next). Then pending refunds, the same
    way. Last, the third population: rows past their give-up horizon (the
    tail, ``Payment.poll_tail_at``; refunds by age), up to
    ``PAYMENT_POLL_TAIL_BATCH`` per run, payments first; an open payment
    with a provider object that an older release stopped polling (no
    schedule, no stop evidence, with or without a tail) is taken into the
    tail, and given up at once when its tail has ended. A pending refund an
    older release stopped (``poll_stopped``) gets its stop recorded and its
    payment flagged ``poll_gave_up``.
    ``PAYMENT_POLL_BUDGET_SECONDS`` bounds the run; the report says
    ``truncated`` when a bound stopped it, so a run that is busy and one
    that is hung are told apart in the log line. Refuses once, up front,
    inside a caller's transaction (:class:`ProviderCallInTransaction`).
    """
    from .conf import billing_settings
    from .models import Payment

    _refuse_inside_transaction("poll_payments")
    batch = int(batch or billing_settings.PAYMENT_POLL_BATCH or 100)
    budget = float(budget_seconds or billing_settings.PAYMENT_POLL_BUDGET_SECONDS or 50)
    tail_batch = max(0, int(billing_settings.PAYMENT_POLL_TAIL_BATCH or 0))
    started = time.monotonic()
    now = timezone.now()
    from django.db.models import Q

    scan = batch * DESK_SCAN_FACTOR
    # An intent past its bound is due whatever its schedule: it expires
    # (unless the provider rejected its re-submit: a person decides).
    due_rows = Payment.objects.filter(
        Q(next_check_at__lte=now)
        | (_unscheduled_intents_q() & Q(created_at__lt=now - _intent_bound()))
    ).order_by("next_check_at")
    waiting = list(due_rows.filter(last_error=REVIEW_DESK_CHANGED)[: scan + 1])
    measured = due_rows.exclude(last_error=REVIEW_DESK_CHANGED).filter(_measured_q())
    live = list(measured.filter(poll_tail_at__isnull=True)[: scan + 1])
    tail = list(measured.filter(poll_tail_at__isnull=False)[: tail_batch + 1])
    if len(tail) <= tail_batch:
        tail += list(_stopped_without_record()
                     .order_by("created_at")[: tail_batch + 1 - len(tail)])
    _adopt_stopped_refunds(scan)
    truncated = len(waiting) > scan or len(live) > scan
    waiting, live = waiting[:scan], live[:scan]
    report = {"due": len(waiting) + len(live), "checked": 0, "changed": 0, "unavailable": 0,
              "desk_changed": 0, "errors": 0, "truncated": truncated, "budget_seconds": budget,
              "tail_due": len(tail), "tail_checked": 0}
    logger.info("billing.poll_payments: handling %s due payment(s), %s waiting for their "
                "desk, %s in the tail, budget %ss", len(live), len(waiting), len(tail), budget)

    def over_budget():
        return time.monotonic() - started > budget

    released = []
    for payment in waiting:
        if over_budget():
            report["truncated"] = True
            break
        try:
            outcome = _check_desk(payment)
            report["checked"] += 1
            if outcome == "released":
                released.append(payment)
            elif outcome == REVIEW_DESK_CHANGED:
                report["desk_changed"] += 1
            elif outcome == "applied":
                report["changed"] += 1
        except (ProviderUnavailable, PaymentBusy):
            report["unavailable"] += 1
            _reschedule(payment)
        except Exception:  # noqa: BLE001 — one bad row must not stop the sweep
            report["errors"] += 1
            logger.exception("billing.poll_payments: payment %s failed", payment.id)
            _reschedule(payment)
    tail += [p for p in released if p.poll_tail_at is not None]
    released = [p for p in released if p.poll_tail_at is None]
    _ask_payments(live + released, batch, report, over_budget)
    live_refunds, tail_refunds = _due_refunds(report, batch=batch, tail_batch=tail_batch)
    _ask_refunds(live_refunds, report, over_budget)
    # The tail: after every live row, within its own budget.
    asked = _ask_payments(tail, tail_batch, report, over_budget, tail=True)
    _ask_refunds(tail_refunds[: max(0, tail_batch - asked)], report, over_budget, tail=True)
    if len(tail) + len(tail_refunds) > tail_batch:
        report["truncated"] = True
    _log_desk_waits()
    report["elapsed_seconds"] = round(time.monotonic() - started, 3)
    logger.info("billing.poll_payments: %s", report)
    return report


def _measured_q():
    """Which scheduled payments a poll run asks about."""
    from django.db.models import Q

    return (Q(status__in=_OPEN) | Q(status="expired", status_reason=REASON_PROVIDER_UNCONFIRMED)
            | Q(desk_changed_at__isnull=False))


def _unscheduled_intents_q():
    """Intents with no schedule: polled once they pass the intent bound."""
    from django.db.models import Q

    return Q(next_check_at__isnull=True, status="created", provider_ref="",
             poll_gave_up_at__isnull=True)


def _unfinished_refunds():
    """Pending refunds the poll has not given up on."""
    from .models import PaymentRefund, RefundStatus

    return PaymentRefund.objects.filter(status=RefundStatus.PENDING,
                                        poll_gave_up_at__isnull=True)


def _unsettled() -> tuple[tuple, object]:
    """Everything a poll run can still act on, due now or later:
    ``(payment querysets, refund queryset)``. The payment querysets do not
    overlap."""
    from django.db.models import Q

    from .models import Payment

    scheduled = Payment.objects.filter(
        Q(next_check_at__isnull=False),
        _measured_q() | Q(last_error=REVIEW_DESK_CHANGED))
    intents = Payment.objects.filter(_unscheduled_intents_q())
    return (scheduled, intents, _stopped_without_record()), _unfinished_refunds()


def has_unsettled_rows() -> bool:
    """Whether a poll run has anything to act on. One query."""
    payments, refunds = _unsettled()
    first, *rest = [rows.order_by().values_list("pk", flat=True)
                    for rows in (*payments, refunds)]
    return first.union(*rest, all=True).exists()


def count_unsettled_rows() -> tuple[int, int]:
    """``(payments, refunds)`` behind :func:`has_unsettled_rows`."""
    payments, refunds = _unsettled()
    return sum(rows.count() for rows in payments), refunds.count()


def _stopped_without_record():
    """Open payments with a provider object that nothing polls and nothing
    records as stopped: an older release cleared the schedule (at its
    horizon, or of a row already in the tail). A payment whose review a
    person resolved inside its tail stays stopped."""
    from django.db.models import Exists, OuterRef

    from .models import Payment, PaymentStatusChange

    resolved = PaymentStatusChange.objects.filter(
        payment_id=OuterRef("pk"), reason=OPERATOR_RESOLVED,
        created_at__gte=OuterRef("poll_tail_at"))
    return (Payment.objects.filter(next_check_at__isnull=True, status__in=_OPEN,
                                   poll_gave_up_at__isnull=True)
            .exclude(provider_ref="").exclude(Exists(resolved)))


def _adopt_stopped_refunds(limit: int) -> None:
    """Pending refunds an older release stopped (``last_error =
    "poll_stopped"``) without recording the stop: record it now
    (``poll_gave_up_at``) and flag their payments ``poll_gave_up``. They are
    not polled again; a person measures them (``close_stuck_refund``) or,
    without a provider object, records their outcome
    (``record_refund_outcome``)."""
    for refund in _unfinished_refunds().filter(
            last_error=REFUND_POLL_STOPPED).order_by("created_at")[:limit]:
        _give_up_refund(refund, "an older release stopped polling it", SOURCE_POLL)


def _ask_payments(rows, limit: int, report: dict, over_budget, *, tail: bool = False) -> int:
    """Measure *rows* at the provider, at most *limit* asked. Returns how
    many were asked (a desk comparison asks nobody and is not counted)."""
    asked = 0
    for payment in rows:
        if over_budget() or asked >= limit:
            report["truncated"] = True
            break
        try:
            outcome = refresh_payment(payment, source=SOURCE_POLL)
            report["checked"] += 1
            if outcome == REVIEW_DESK_CHANGED:
                report["desk_changed"] += 1
            else:
                asked += 1
            if outcome in ("applied", "review", "submitted"):
                report["changed"] += 1
        except (ProviderUnavailable, PaymentBusy):
            asked += 1
            report["unavailable"] += 1
            _reschedule(payment)
        except Exception:  # noqa: BLE001 — one bad row must not stop the sweep
            asked += 1
            report["errors"] += 1
            logger.exception("billing.poll_payments: payment %s failed", payment.id)
            _reschedule(payment)
    if tail:
        report["tail_checked"] += asked
    return asked


def _log_desk_waits() -> None:
    """One line per run: how many polled rows wait for their desk to match."""
    from .models import Payment, PaymentRefund, RefundStatus

    payments_waiting = Payment.objects.filter(next_check_at__isnull=False,
                                              last_error=REVIEW_DESK_CHANGED).count()
    refunds_waiting = PaymentRefund.objects.filter(status=RefundStatus.PENDING,
                                                   last_error=REVIEW_DESK_CHANGED).count()
    if payments_waiting or refunds_waiting:
        logger.warning(
            "billing.poll_payments: %s payment(s) and %s refund(s) wait for the live "
            "merchant to match their desk; nothing is asked at the provider until it does",
            payments_waiting, refunds_waiting,
        )


def _reschedule(payment) -> None:
    from .models import Payment

    with transaction.atomic():
        row = Payment.objects.select_for_update().get(pk=payment.pk)
        if row.status in _OPEN or _late_row(row) or _remeasure(row):
            # Unmeasured: the row slows into the tail at its horizon and
            # stops at the tail's end, never closed by the lack of an answer.
            events = _poll_stop_events(row, _schedule_next_check(row, timezone.now()),
                                       SOURCE_POLL)
            row.save(update_fields=["next_check_at", "check_attempts", "last_error",
                                    "needs_review", "review_reason", "poll_tail_at",
                                    "poll_gave_up_at", "updated_at"])
            _emit_facts(row, events)


# ─── Refunds ──────────────────────────────────────────────────────────


def refund_payment(payment_id, *, idempotency_key: str, amount_minor: Optional[int] = None,
                   requested_by: str = "", reason: str = ""):
    """Refund (part of) a succeeded payment. Returns the ``PaymentRefund``.

    The refund row is the checkpoint: written first, unique per
    ``(payment, key)``; the provider is asked with the row id as its
    idempotence key, so a retry re-sends the same refund and never a second.

    While the payment's desk and the live merchant's both exist and differ
    (or no usable merchant answers for a payment that recorded its desk),
    nothing is asked and the call is refused (409 ``payments_unavailable``,
    reason ``desk_changed``); nothing is recorded on the payment (a replay of
    a pending refund records the refund's desk evidence), and the same call
    goes through once the desks match again.
    """
    from .models import Payment, PaymentRefund, RefundStatus

    _refuse_inside_transaction("refund_payment")
    key = str(idempotency_key or "").strip()
    if not key or len(key) > 255:
        raise PaymentError(400, "error.400.idempotency_key_invalid")
    blocked_by = None
    with transaction.atomic():
        payment = Payment.objects.select_for_update().get(pk=payment_id)
        existing = PaymentRefund.objects.filter(payment=payment, idempotency_key=key).first()
        if existing is not None:
            if amount_minor is not None and int(amount_minor) != existing.amount_minor:
                raise PaymentError(409, "error.409.idempotency_key_reused")
            refund = existing
            if (refund.status == RefundStatus.PENDING and refund.submitted is not False
                    and timezone.now() - refund.created_at > RESUBMIT_WINDOW):
                # The provider no longer remembers this key: re-sending
                # could pay the refund out twice. A person checks it.
                logger.error(
                    "billing: refund %s of payment %s is unconfirmed past the "
                    "provider's idempotence window; not re-sent — check it at "
                    "the provider", refund.id, payment.id,
                )
                raise PaymentError(502, "error.502.payment_provider_unavailable")
        else:
            if payment.status != "succeeded":
                raise PaymentError(409, "error.409.payment_not_refundable")
            taken = _captured_minor(payment)
            open_refunds = sum(
                PaymentRefund.objects.filter(payment=payment)
                .exclude(status=RefundStatus.FAILED)
                .values_list("amount_minor", flat=True)
            )
            remaining = taken - open_refunds
            amount = remaining if amount_minor is None else int(amount_minor)
            if amount <= 0 or amount > remaining:
                raise PaymentError(409, "error.409.refund_amount_invalid",
                                   data={"refundable_minor": max(remaining, 0)})
            # No row without a merchant: a pending row is what the polling
            # job re-sends, and this caller is told nothing was refunded.
            try:
                merchant = _caller_merchant(payment.scope_key)
            except MerchantResolverFailed as exc:
                raise PaymentError(502, "error.502.payment_provider_unavailable") from exc
            if _desk_changed(payment, merchant):
                blocked_by = True
            elif merchant is None:
                raise PaymentError(409, "error.409.payments_unavailable", "not_configured",
                                   data={"reason": "not_configured"})
            else:
                refund = PaymentRefund.objects.create(
                    payment=payment, amount_minor=amount, idempotency_key=key,
                    requested_by=str(requested_by)[:64], reason=str(reason)[:255],
                    submitted=False,
                )
    if blocked_by is not None:
        _refuse_refund_for_desk()
    if refund.status != RefundStatus.PENDING:
        return refund
    try:
        merchant = _caller_merchant(payment.scope_key)
    except MerchantResolverFailed as exc:
        raise PaymentError(502, "error.502.payment_provider_unavailable") from exc
    if _desk_changed(payment, merchant):
        if existing is not None:
            _refund_desk_mismatch(refund)        # a replay met the mismatch
        _refuse_refund_for_desk()
    if merchant is None:
        raise PaymentError(409, "error.409.payments_unavailable", "not_configured",
                           data={"reason": "not_configured"})
    provider = get_reference_provider(payment.provider)
    first = _claim_first_send(refund)
    try:
        result = provider.refund_payment(
            merchant=merchant,
            provider_ref=payment.provider_ref,
            amount_minor=refund.amount_minor,
            currency=payment.currency,
            idempotence_key=str(refund.id),
        )
    except (ProviderUnavailable, ProviderNotConfiguredError, ReferencePaymentsUnsupported) as exc:
        PaymentRefund.objects.filter(pk=refund.pk).update(last_error=str(exc)[:255])
        raise PaymentError(502, "error.502.payment_provider_unavailable") from exc
    except ProviderRejected as exc:
        if not first and not refund.provider_ref:
            # A replay re-sends a refund whose first answer never arrived: the
            # rejection says nothing about the refund that send may have made.
            _give_up_refund(refund, f"the provider rejected its re-send ({exc.code})",
                            SOURCE_CREATE, REVIEW_RESUBMIT_REJECTED)
            return PaymentRefund.objects.get(pk=refund.pk)
        answer, rejected = None, exc.code
    else:
        answer, rejected = result, ""
    try:
        _apply_refund(refund.pk, answer, source=SOURCE_CREATE, rejected=rejected)
    except PaymentBusy as exc:
        # Nothing written: the refund stays pending and is measured again.
        PaymentRefund.objects.filter(pk=refund.pk).update(last_error=str(exc)[:255])
    return PaymentRefund.objects.get(pk=refund.pk)


def _claim_first_send(refund) -> bool:
    """Record, before the provider call, that *refund* is sent. True when
    this is its first send (the row was written unsent and nobody sent it
    since): only then does a rejection fail it. A row an older release
    wrote (``submitted`` NULL) is taken as sent."""
    from .models import PaymentRefund, RefundStatus

    return bool(PaymentRefund.objects.filter(
        pk=refund.pk, status=RefundStatus.PENDING, submitted=False,
    ).update(submitted=True, updated_at=timezone.now()))


#: Provider refund words billing reads as "the refund will not happen".
_REFUND_FAILED_WORDS = ("failed", "cancelled", "canceled", "rejected")


def _apply_refund(refund_pk, result: Optional[ProviderRefund], *, source: str,
                  rejected: str = "", by: Optional[tuple] = None) -> str:
    """Apply one MEASURED refund answer. Returns the outcome.

    Exactly once per refund: under the payment and refund row locks a
    refund leaves ``pending`` once, and only that transition emits —
    ``payment.refunded`` on success, ``payment.refund_failed`` when the
    provider refused or cancelled it (recorded with the provider's reason,
    never dropped). Outcomes: ``applied``, ``pending`` (still open at the
    provider), ``duplicate`` (already final), ``rejected`` (the object is
    not this refund's).

    A provider answer for a pending refund is its measurement through the
    desk: it ends the refund's desk evidence, and the payment's
    ``desk_unreachable`` clears when no owner remains. *by* (``(actor,
    note)``) marks *result* as the outcome a person recorded: a review it
    clears is cleared by ``operator``.

    A lost lock wait rolls the transaction back and runs it once more; a
    second loss is :class:`PaymentBusy`, nothing written.
    """
    return _with_lock_retry(
        f"applying the provider's answer to refund {refund_pk}",
        lambda: _apply_refund_once(refund_pk, result, source, rejected, by))


def _apply_refund_once(refund_pk, result: Optional[ProviderRefund], source: str,
                       rejected: str, by: Optional[tuple]) -> str:
    from .models import Payment, PaymentRefund, RefundStatus

    with transaction.atomic():
        payment_id = PaymentRefund.objects.filter(pk=refund_pk).values_list(
            "payment_id", flat=True).get()
        payment = Payment.objects.select_for_update().get(pk=payment_id)
        refund = PaymentRefund.objects.select_for_update().get(pk=refund_pk)
        if result is not None:
            if refund.provider_ref and result.provider_ref and refund.provider_ref != result.provider_ref:
                return "rejected"
            if result.payment_ref and payment.provider_ref and result.payment_ref != payment.provider_ref:
                return "rejected"
        if refund.status != RefundStatus.PENDING:
            return "duplicate"
        refund.last_error = ""
        refund.desk_changed_at = None
        if (payment.needs_review and payment.review_reason == REVIEW_DESK_UNREACHABLE
                and not _desk_owners_remain(payment, besides=refund.pk)):
            cleared = _clear_desk_unreachable(payment, source, by)
            payment.save(update_fields=["needs_review", "review_reason", "updated_at"])
            _emit_facts(payment, [cleared])
        if result is None:
            target = RefundStatus.FAILED
            refund.reason = (refund.reason or f"provider_rejected:{rejected}")[:255]
        else:
            refund.provider_ref = result.provider_ref or refund.provider_ref
            refund.provider_status = result.provider_status or refund.provider_status
            word = str(result.status or "").lower()
            if word == RefundStatus.SUCCEEDED:
                target = RefundStatus.SUCCEEDED
            elif word in _REFUND_FAILED_WORDS:
                target = RefundStatus.FAILED
                refund.reason = (result.reason or refund.reason
                                 or f"provider_{result.provider_status or word}")[:255]
            else:
                refund.save()
                return "pending"
        refund.status = target
        refund.save()
        stop_cleared = _clear_stop_review(payment, source, besides=refund.pk, by=by)
        if stop_cleared:
            payment.save(update_fields=["needs_review", "review_reason", "updated_at"])
            _emit_facts(payment, stop_cleared)
        if target == RefundStatus.SUCCEEDED:
            measured = result.amount_minor if result is not None else None
            amount = refund.amount_minor if measured is None else int(measured)
            payment.refunded_minor += amount
            if payment.refunded_minor >= _captured_minor(payment):
                _release_claims(payment)
            fields = ["refunded_minor", "updated_at"]
            events = [EVENT_REFUNDED]
            if measured is None or int(measured) != refund.amount_minor:
                # The provider returned another sum than was asked for (or
                # did not say): the money moved, a person reconciles it.
                if _flag_review(payment, REVIEW_REFUND_MISMATCH, source,
                                refund.provider_status, payment.status):
                    events.append(_review_event(REVIEW_REFUND_MISMATCH))
                fields += ["needs_review", "review_reason"]
            payment.save(update_fields=fields)
            for event in events:
                name, why = event if isinstance(event, tuple) else (event, None)
                body = _payload(payment, review_reason=why)
                if name == EVENT_REFUNDED:
                    body.update({"refund_id": str(refund.id), "refund_amount_minor": amount,
                                 "refunded_minor": payment.refunded_minor})
                emit(name, body, key=str(refund.id) if name == EVENT_REFUNDED else str(payment.id))
        else:
            logger.warning("billing: refund %s of payment %s failed at the provider (%s)",
                           refund.id, payment.id, refund.reason)
            body = _payload(payment)
            body.update({"refund_id": str(refund.id), "refund_amount_minor": refund.amount_minor,
                         "refunded_minor": payment.refunded_minor,
                         "refund_status": refund.provider_status or "failed",
                         "refund_reason": refund.reason})
            emit(EVENT_REFUND_FAILED, body, key=str(refund.id))
    return "applied"


def refresh_refund(refund, *, source: str = SOURCE_POLL) -> str:
    """Measure a pending *refund* at its provider and apply the answer.

    A refund whose create never answered is re-sent with its key inside the
    provider's idempotence window (the same refund, never a second one);
    past it the refund is left to a person (``unsubmitted``: its payment is
    flagged ``poll_gave_up``, and ``desk_unreachable`` when the refund
    carries desk evidence: a mismatch seen and no answer for it since). A
    refund never sent (``submitted`` False) is sent at any age, and the
    rejection of that first send fails it. A re-send the provider rejects
    leaves the refund pending and flags the payment ``resubmit_rejected``
    (answered ``resubmit_rejected``). Raises
    ``ProviderUnavailable`` when the provider cannot be asked, and
    :class:`ProviderCallInTransaction` inside a caller's transaction. While
    the desk differs (as in ``refund_payment``) nothing is asked and the
    refund is measured again later (``desk_changed``). A merchant resolver
    that raises is ``ProviderUnavailable`` too (logged with the scope).
    """
    return _refresh_refund(refund, source=source, polled=False)


def _refresh_refund(refund, *, source: str, polled: bool) -> str:
    """:func:`refresh_refund`; the poll (*polled*) meets a raising resolver
    as a plain error of that row, like every other error of the sweep."""
    from .models import PaymentRefund, RefundStatus

    _refuse_inside_transaction("refresh_refund")
    if refund.status != RefundStatus.PENDING:
        return "duplicate"
    payment = refund.payment
    merchant = (resolve_merchant(payment.scope_key) if polled
                else _caller_merchant(payment.scope_key))
    if _desk_changed(payment, merchant):
        _refund_desk_mismatch(refund)
        return REVIEW_DESK_CHANGED
    if merchant is None:
        raise ProviderUnavailable("no merchant for the payment's scope")
    _refund_desk_matches(refund)
    provider = get_reference_provider(payment.provider)
    if not refund.provider_ref:
        unsent = PaymentRefund.objects.filter(pk=refund.pk, submitted=False).exists()
        if not unsent and timezone.now() - refund.created_at > RESUBMIT_WINDOW:
            _give_up_refund(refund, "its create never answered and the provider's "
                                    "idempotence window has passed", source)
            return "unsubmitted"
        first = _claim_first_send(refund)
        try:
            result = provider.refund_payment(
                merchant=merchant, provider_ref=payment.provider_ref,
                amount_minor=refund.amount_minor, currency=payment.currency,
                idempotence_key=str(refund.id),
            )
        except ProviderRejected as exc:
            _journal(payment.provider, payment, "", "refund", source, None, True,
                     "rejected", exc.code)
            if first:
                return _apply_refund(refund.pk, None, source=source, rejected=exc.code)
            _give_up_refund(refund, f"the provider rejected its re-send ({exc.code})", source,
                            REVIEW_RESUBMIT_REJECTED)
            return REVIEW_RESUBMIT_REJECTED
        except (ProviderNotConfiguredError, ReferencePaymentsUnsupported) as exc:
            raise ProviderUnavailable(str(exc)) from exc
        _journal(payment.provider, payment, result.provider_ref, "refund", source, None, True,
                 "accepted", "", result.provider_status)
        return _apply_refund(refund.pk, result, source=source)
    try:
        result = provider.fetch_refund(merchant=merchant, provider_ref=refund.provider_ref)
    except (ProviderUnavailable, ProviderNotConfiguredError, ReferencePaymentsUnsupported) as exc:
        PaymentRefund.objects.filter(pk=refund.pk).update(
            last_error=f"fetch: {exc}"[:255], updated_at=timezone.now())
        _journal(payment.provider, payment, refund.provider_ref, "refund.fetch", source, None,
                 False, "error", str(exc))
        raise ProviderUnavailable(str(exc)) from exc
    outcome = _apply_refund(refund.pk, result, source=source)
    _journal(payment.provider, payment, refund.provider_ref, "refund.fetch", source, None, True,
             outcome[:16], "", result.provider_status)
    return outcome


def _refund_desk_mismatch(refund) -> None:
    """Nothing asked while the desk differs; the refund keeps its normal
    polling and horizon. Records the evidence (``desk_changed_at``, kept
    until a provider answer for the refund) and the informational marker
    ``last_error = "desk_changed"``."""
    from .models import PaymentRefund, RefundStatus

    now = timezone.now()
    rows = PaymentRefund.objects.filter(pk=refund.pk, status=RefundStatus.PENDING)
    rows.update(last_error=REVIEW_DESK_CHANGED, updated_at=now)
    rows.filter(desk_changed_at__isnull=True).update(desk_changed_at=now)
    refund.last_error = REVIEW_DESK_CHANGED
    refund.desk_changed_at = refund.desk_changed_at or now


def _refund_desk_matches(refund) -> None:
    """The desk matches (again): drop the refund's informational marker. The
    evidence stays until the refund is answered."""
    from .models import PaymentRefund

    if refund.last_error != REVIEW_DESK_CHANGED:
        return
    PaymentRefund.objects.filter(pk=refund.pk, last_error=REVIEW_DESK_CHANGED).update(
        last_error="", updated_at=timezone.now())
    refund.last_error = ""


def _refund_has_evidence(refund) -> bool:
    """The refund saw a desk mismatch and has not been answered since (read
    from the row: another worker may have stamped or measured it)."""
    from .models import PaymentRefund

    return PaymentRefund.objects.filter(pk=refund.pk, desk_changed_at__isnull=False).exists()


def _give_up_refund(refund, why: str, source: str, reason: str = REVIEW_POLL_GAVE_UP) -> None:
    """Stop measuring a pending refund without a final answer: it stays
    pending, records ``poll_gave_up_at`` and flags its payment *reason*
    (and ``desk_unreachable`` when the refund carries desk evidence)."""
    from .models import PaymentRefund, RefundStatus

    now = timezone.now()
    stopped = PaymentRefund.objects.filter(
        pk=refund.pk, status=RefundStatus.PENDING, poll_gave_up_at__isnull=True,
    ).update(next_check_at=None, poll_gave_up_at=now, updated_at=now)
    if not stopped:
        return
    logger.error(
        "billing: refund %s of payment %s is still pending: %s; polling stops "
        "(needs_review: %s) — check it at the provider", refund.id, refund.payment_id, why,
        reason,
    )
    if _refund_has_evidence(refund):
        _flag_payment_review(refund.payment_id, REVIEW_DESK_UNREACHABLE, source)
    _flag_payment_review(refund.payment_id, reason, source)


def _refund_wait(refund, now) -> float:
    """Seconds between two looks at a live refund: half its age, between the
    first interval and the ceiling."""
    from .conf import billing_settings

    first = _poll_first()
    ceiling = max(first, int(billing_settings.PAYMENT_POLL_MAX_INTERVAL_SECONDS or 1800))
    age = (now - refund.created_at).total_seconds()
    return min(ceiling, max(first, age / 2))


def _refund_due(refund, now) -> bool:
    """A refund written before ``next_check_at`` existed: due when the last
    look is :func:`_refund_wait` old."""
    return (now - refund.updated_at).total_seconds() >= _refund_wait(refund, now)


def _reschedule_refund(refund, source: str = SOURCE_POLL) -> None:
    """After a look that left the refund pending: the next look. Past the
    give-up horizon (from its creation) the refund is in the tail, asked
    every ``PAYMENT_POLL_TAIL_INTERVAL_SECONDS``; entering it with desk
    evidence flags the payment ``desk_unreachable``; past the tail's end it
    is given up (:func:`_give_up_refund`)."""
    from .conf import billing_settings
    from .models import PaymentRefund, RefundStatus

    now = timezone.now()
    row = PaymentRefund.objects.filter(pk=refund.pk, status=RefundStatus.PENDING,
                                       poll_gave_up_at__isnull=True).first()
    if row is None:
        return
    give_up = int(billing_settings.PAYMENT_POLL_GIVE_UP_SECONDS or 0)
    age = now - row.created_at
    if not give_up or age <= timedelta(seconds=give_up):
        PaymentRefund.objects.filter(pk=row.pk).update(
            next_check_at=now + timedelta(seconds=_refund_wait(row, now)), updated_at=now)
        return
    tail_interval, tail_length = _tail_settings()
    if age > timedelta(seconds=give_up + tail_length):
        _give_up_refund(row, f"no final answer {give_up + tail_length}s after it was asked",
                        source)
        return
    PaymentRefund.objects.filter(pk=row.pk).update(
        next_check_at=now + timedelta(seconds=tail_interval), updated_at=now)
    if age <= timedelta(seconds=give_up + tail_interval):
        logger.error(
            "billing: refund %s of payment %s still pending after %ss; asked every %ss for "
            "%ss more, then its payment goes to review", row.id, row.payment_id, give_up,
            tail_interval, tail_length,
        )
    if row.desk_changed_at is not None:
        # Past the horizon with desk evidence: the payment owes
        # desk_unreachable (raised once; a later look finds it raised).
        _flag_payment_review(row.payment_id, REVIEW_DESK_UNREACHABLE, source)


def _due_refunds(report: dict, *, batch: int, tail_batch: int) -> tuple[list, list]:
    """Pending refunds due for a look (the provider's refund callback may be
    lost, and a refund that ends cancelled may send none at all): ``(live,
    tail)``, oldest due first. A refund by ``next_check_at``; one written
    before that column existed by its age (:func:`_refund_due`). Not polled:
    a refund given up (``poll_gave_up_at``) or stopped by an older release
    (``last_error = "poll_stopped"``)."""
    from django.db.models import Q

    from .conf import billing_settings

    now = timezone.now()
    give_up = int(billing_settings.PAYMENT_POLL_GIVE_UP_SECONDS or 0)
    pending = (_unfinished_refunds().select_related("payment")
               .exclude(last_error=REFUND_POLL_STOPPED))
    young = Q(created_at__gte=now - timedelta(seconds=give_up)) if give_up else Q()

    def due(rows, limit):
        scheduled = list(rows.filter(next_check_at__lte=now).order_by("next_check_at")[:limit])
        legacy = rows.filter(next_check_at__isnull=True,
                             updated_at__lte=now - timedelta(seconds=_poll_first()))
        return scheduled + [r for r in legacy.order_by("updated_at")[: limit * 4]
                            if _refund_due(r, now)][: max(0, limit - len(scheduled))]

    live = due(pending.filter(young), batch + 1)
    tail = due(pending.exclude(young), tail_batch + 1) if give_up else []
    report.update({"refunds_due": min(len(live), batch), "refunds_checked": 0,
                   "refunds_changed": 0, "refunds_unavailable": 0})
    if len(live) > batch:
        report["truncated"] = True
    return live[:batch], tail


def _ask_refunds(rows, report: dict, over_budget, *, tail: bool = False) -> None:
    for refund in rows:
        if over_budget():
            report["truncated"] = True
            break
        try:
            outcome = _refresh_refund(refund, source=SOURCE_POLL, polled=True)
            report["refunds_checked"] += 1
            if outcome == "applied":
                report["refunds_changed"] += 1
            elif outcome not in ("duplicate", "unsubmitted", REVIEW_RESUBMIT_REJECTED):
                _reschedule_refund(refund)
        except (ProviderUnavailable, PaymentBusy):
            report["refunds_unavailable"] += 1
            _reschedule_refund(refund)
        except Exception:  # noqa: BLE001 — one bad row must not stop the sweep
            report["errors"] += 1
            logger.exception("billing.poll_payments: refund %s failed", refund.id)
            _reschedule_refund(refund)
        if tail:
            report["tail_checked"] += 1


def _handle_refund_callback(provider_name: str, provider, verdict, source_ip) -> tuple[int, str]:
    """A provider callback about a refund: re-fetch the refund, apply that.

    The body only names the refund; its status and amount are never read.
    """
    from .models import PaymentRefund, RefundStatus

    refund = (PaymentRefund.objects.select_related("payment")
              .filter(provider_ref=verdict.refund_ref, payment__provider=provider_name).first())
    if refund is None:
        # Unknown, or the create's answer was lost before the id was stored:
        # the polling job re-sends that refund by its key and learns the id.
        _journal(provider_name, None, verdict.refund_ref, verdict.event_type,
                 SOURCE_CALLBACK, source_ip, True, "unmatched", "no refund")
        return 200, "unmatched"
    payment = refund.payment
    if verdict.provider_ref and payment.provider_ref and verdict.provider_ref != payment.provider_ref:
        _journal(provider_name, payment, verdict.refund_ref, verdict.event_type,
                 SOURCE_CALLBACK, source_ip, True, "rejected", "payment mismatch")
        return 200, "rejected"
    try:
        merchant = resolve_merchant(payment.scope_key)
    except Exception as exc:  # noqa: BLE001 — a failed lookup is transient: redelivered
        logger.exception("billing: merchant lookup failed for refund %s", refund.id)
        _journal(provider_name, payment, verdict.refund_ref, verdict.event_type,
                 SOURCE_CALLBACK, source_ip, True, "error", f"resolver: {type(exc).__name__}")
        return 503, "error"
    if merchant is None and not _desk_changed(payment, merchant):
        _journal(provider_name, payment, verdict.refund_ref, verdict.event_type,
                 SOURCE_CALLBACK, source_ip, True, "error", "no merchant")
        return 503, "error"
    if _desk_changed(payment, merchant):
        if refund.status != RefundStatus.PENDING:
            # Final already: nothing to measure, nothing to touch.
            _journal(provider_name, payment, verdict.refund_ref, verdict.event_type,
                     SOURCE_CALLBACK, source_ip, True, "duplicate", REVIEW_DESK_CHANGED)
            return 200, "duplicate"
        _journal(provider_name, payment, verdict.refund_ref, verdict.event_type,
                 SOURCE_CALLBACK, source_ip, True, "error", REVIEW_DESK_CHANGED)
        _refund_desk_mismatch(refund)
        return 503, "error"
    _refund_desk_matches(refund)
    try:
        result = provider.fetch_refund(merchant=merchant, provider_ref=verdict.refund_ref)
    except (ProviderUnavailable, ProviderNotConfiguredError, ReferencePaymentsUnsupported) as exc:
        PaymentRefund.objects.filter(pk=refund.pk).update(
            last_error=f"fetch: {exc}"[:255], updated_at=timezone.now())
        _journal(provider_name, payment, verdict.refund_ref, verdict.event_type,
                 SOURCE_CALLBACK, source_ip, True, "error", str(exc))
        return 503, "error"
    try:
        outcome = _apply_refund(refund.pk, result, source=SOURCE_CALLBACK)
    except PaymentBusy as exc:
        _journal(provider_name, payment, verdict.refund_ref, verdict.event_type,
                 SOURCE_CALLBACK, source_ip, True, "error", str(exc), result.provider_status)
        return 503, "error"
    _journal(provider_name, payment, verdict.refund_ref, verdict.event_type,
             SOURCE_CALLBACK, source_ip, True, outcome[:16], "", result.provider_status)
    return 200, outcome


# ─── Settlement (the reference owner's answer) ──────────────────────


def record_settlement(payment_id, status: str, reason: str = ""):
    """Record what the reference owner did with a payment's money.

    ``settled`` / ``needs_review`` / ``pending``. Billing stores it so the
    payer and the cabinet read one answer; it never derives it.
    """
    from .models import Payment, SettlementStatus

    if status not in SettlementStatus.values:
        raise PaymentError(400, "error.400.settlement_status_invalid")
    with transaction.atomic():
        payment = Payment.objects.select_for_update().get(pk=payment_id)
        payment.settlement_status = status
        payment.settlement_reason = str(reason or "")[:255]
        payment.save(update_fields=["settlement_status", "settlement_reason", "updated_at"])
    return payment


# ─── A person ends a review ──────────────────────────────────────────


class ReviewNotOpen(Exception):
    """``resolve_review`` was asked about a payment with no open review."""


def resolve_review(payment, *, actor: str, note: str = ""):
    """A person ends the payment's review. Returns the payment.

    Clears ``needs_review`` / ``review_reason`` and the evidence every object
    owes the review by (``Payment.desk_changed_at`` and ``poll_gave_up_at``,
    the desk evidence of its pending refunds; a refund billing stopped
    measuring stays stopped and owes nothing to this episode any more; a
    final row's callback-scheduled re-measurement is dropped),
    writes a history row (``review_resolved``, source ``operator``, *actor*,
    *note*) and emits ``payment.review_cleared`` (``cleared_by: operator``).
    Moves no money and changes no status: a refund or a settlement is its
    own call. A later measurement that contradicts the record opens a new
    episode and raises its fact again. Raises :class:`ReviewNotOpen` when
    the payment is not in review, ``ValueError`` without an *actor*.
    """
    from .models import Payment, PaymentRefund, RefundStatus

    actor = str(actor or "").strip()
    if not actor:
        raise ValueError("resolve_review needs the actor who resolved the review")
    note = str(note or "").strip()
    with transaction.atomic():
        row = Payment.objects.select_for_update().get(pk=getattr(payment, "pk", payment))
        if not row.needs_review:
            raise ReviewNotOpen(f"payment {row.pk} is not in review")
        reason = row.review_reason
        now = timezone.now()
        PaymentRefund.objects.filter(
            payment_id=row.pk, status=RefundStatus.PENDING, desk_changed_at__isnull=False,
        ).update(desk_changed_at=None, updated_at=now)
        if _remeasure(row):
            row.next_check_at = None
            if row.last_error == REVIEW_DESK_CHANGED:
                row.last_error = ""
        row.desk_changed_at = None
        row.poll_gave_up_at = None
        row.needs_review = False
        row.review_reason = ""
        _record_change(row, row.status, row.status, False, OPERATOR_RESOLVED, SOURCE_OPERATOR, "",
                       actor=actor, note=note)
        row.save(update_fields=["needs_review", "review_reason", "desk_changed_at",
                                "poll_gave_up_at", "next_check_at", "last_error", "updated_at"])
        _emit_facts(row, [_cleared_event(reason, CLEARED_BY_OPERATOR, actor=actor[:64],
                                         note=note[:255])])
    return row


class PaymentNotClosable(Exception):
    """``close_stuck_payment`` closed nothing. ``reason``: ``not_open`` (the
    row is final already), ``no_provider_object`` (nothing to measure: the
    create never answered), ``unmeasured`` (the provider or the merchant
    could not be asked, or the desk differs), ``not_final`` (the provider
    still answers open), ``paid`` (the provider took the money: the answer
    is applied as such). From ``record_payment_outcome`` also
    ``has_provider_object`` (there is one to measure: ``close_stuck_payment``)
    and ``not_stopped`` (billing still submits or expires it); from
    ``attach_provider_object`` also ``foreign_object`` (the object is not
    this payment's) and ``amount_mismatch`` (it holds another sum)."""

    def __init__(self, reason: str, detail: str = ""):
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason


def close_stuck_payment(payment, *, actor: str, note: str = ""):
    """A person closes an open payment that is stuck. Returns the payment.

    The provider object is measured first (as ``refresh_payment`` does,
    source ``operator``) and the answer applied by the usual rules; the row
    closes only when that answer is a final "not paid" (``failed``,
    ``cancelled``, ``expired``), with its usual events, and a history row
    (``operator_closed``, source ``operator``, *actor*, *note*) records who
    closed it and why. Anything else closes nothing and raises
    :class:`PaymentNotClosable` — billing never closes a payment it cannot
    see as unpaid. ``ValueError`` without an *actor*;
    :class:`ProviderCallInTransaction` inside a caller's transaction.
    """
    from .models import Payment

    actor = str(actor or "").strip()
    if not actor:
        raise ValueError("close_stuck_payment needs the actor who closes the payment")
    note = str(note or "").strip()
    _refuse_inside_transaction("close_stuck_payment")
    row = Payment.objects.get(pk=getattr(payment, "pk", payment))
    if row.status not in _OPEN:
        raise PaymentNotClosable("not_open", f"payment {row.pk} is {row.status}")
    if not row.provider_ref:
        raise PaymentNotClosable("no_provider_object", f"payment {row.pk} has no provider object")
    try:
        merchant = _caller_merchant(row.scope_key)
        if _desk_changed(row, merchant):
            _desk_mismatch(row.id, SOURCE_OPERATOR)
            raise PaymentNotClosable("unmeasured", "the merchant's desk differs")
        if merchant is None:
            raise PaymentNotClosable("unmeasured", "no merchant for the payment's scope")
        _desk_matches(row, SOURCE_OPERATOR)
        outcome, snapshot = _measure(row, merchant, SOURCE_OPERATOR)
    except ProviderUnavailable as exc:
        raise PaymentNotClosable("unmeasured", str(exc)) from exc
    if snapshot is None:
        raise PaymentNotClosable("unmeasured", "the provider object is not this payment's")
    with transaction.atomic():
        row = Payment.objects.select_for_update().get(pk=row.pk)
        if outcome == "applied" and row.status in _FAILED_TERMINALS:
            _record_change(row, row.status, row.status, False, OPERATOR_CLOSED, SOURCE_OPERATOR,
                           snapshot.provider_status, actor=actor, note=note)
            return row
    if snapshot.status == "succeeded" or snapshot.awaiting_capture:
        raise PaymentNotClosable("paid", f"the provider answers {snapshot.provider_status}")
    if snapshot.status in _OPEN:
        raise PaymentNotClosable("not_final", f"the provider answers {snapshot.provider_status}")
    raise PaymentNotClosable("not_open", f"payment {row.pk} is {row.status}")


class RefundNotClosable(PaymentNotClosable):
    """``close_stuck_refund`` closed nothing. ``reason``: ``not_open`` (the
    refund is final already), ``no_provider_object`` (nothing to measure: its
    create never answered), ``unmeasured`` (the provider or the merchant
    could not be asked, or the desk differs), ``not_final`` (the provider
    still answers open), ``refunded`` (the provider paid it out: the answer
    is applied as such). From ``record_refund_outcome`` also
    ``has_provider_object`` (there is one to measure: ``close_stuck_refund``)
    and ``not_stopped`` (billing still measures or sends it)."""


def close_stuck_refund(refund, *, actor: str, note: str = ""):
    """A person closes a pending refund that is stuck. Returns the refund.

    The rule of :func:`close_stuck_payment`: the provider's refund object is
    measured first (``fetch_refund`` through the payment's desk, source
    ``operator``) and applied by the usual rules; the refund closes only when
    that answer is final "not refunded" (``failed``, ``canceled``,
    ``rejected``), with ``payment.refund_failed``, its amount refundable
    again, and a history row on the payment (``refund_operator_closed``,
    source ``operator``, *actor*, *note*). Anything else closes nothing and
    raises :class:`RefundNotClosable`. ``ValueError`` without an *actor*;
    :class:`ProviderCallInTransaction` inside a caller's transaction.
    """
    from .models import Payment, PaymentRefund, RefundStatus

    actor = str(actor or "").strip()
    if not actor:
        raise ValueError("close_stuck_refund needs the actor who closes the refund")
    note = str(note or "").strip()
    _refuse_inside_transaction("close_stuck_refund")
    row = PaymentRefund.objects.select_related("payment").get(pk=getattr(refund, "pk", refund))
    if row.status != RefundStatus.PENDING:
        raise RefundNotClosable("not_open", f"refund {row.pk} is {row.status}")
    if not row.provider_ref:
        raise RefundNotClosable("no_provider_object", f"refund {row.pk} has no provider object")
    payment = row.payment
    try:
        merchant = _caller_merchant(payment.scope_key)
        if _desk_changed(payment, merchant):
            _refund_desk_mismatch(row)
            raise RefundNotClosable("unmeasured", "the merchant's desk differs")
        if merchant is None:
            raise RefundNotClosable("unmeasured", "no merchant for the payment's scope")
        _refund_desk_matches(row)
        result = get_reference_provider(payment.provider).fetch_refund(
            merchant=merchant, provider_ref=row.provider_ref)
    except (ProviderUnavailable, ProviderNotConfiguredError, ReferencePaymentsUnsupported) as exc:
        _journal(payment.provider, payment, row.provider_ref, "refund.fetch", SOURCE_OPERATOR,
                 None, False, "error", str(exc))
        raise RefundNotClosable("unmeasured", str(exc)) from exc
    def apply():
        with transaction.atomic():
            outcome = _apply_refund(row.pk, result, source=SOURCE_OPERATOR)
            _journal(payment.provider, payment, row.provider_ref, "refund.fetch",
                     SOURCE_OPERATOR, None, True, outcome[:16], "", result.provider_status)
            applied = PaymentRefund.objects.get(pk=row.pk)
            closed = outcome == "applied" and applied.status == RefundStatus.FAILED
            if closed:
                locked = Payment.objects.select_for_update().get(pk=payment.pk)
                _record_change(locked, locked.status, locked.status, False,
                               REFUND_OPERATOR_CLOSED, SOURCE_OPERATOR, result.provider_status,
                               actor=actor, note=note)
            return outcome, applied, closed

    outcome, row, closed = _with_lock_retry(f"closing refund {row.pk}", apply)
    if closed:
        return row
    if outcome == "rejected":
        raise RefundNotClosable("unmeasured", "the provider object is not this refund's")
    if row.status == RefundStatus.SUCCEEDED:
        raise RefundNotClosable("refunded", f"the provider answers {result.provider_status}")
    if row.status == RefundStatus.PENDING:
        raise RefundNotClosable("not_final", f"the provider answers {result.provider_status}")
    raise RefundNotClosable("not_open", f"refund {row.pk} is {row.status}")


#: What a person can record about a refund billing cannot measure: only that
#: no money went back. A payout has a provider object, and is measured.
REFUND_RECORDED_OUTCOMES = ("failed",)


def _recorded_outcome(outcome: str, allowed: tuple, measured_by: str) -> None:
    """Refuse an outcome a person may not record without a provider object."""
    if outcome in allowed:
        return
    if outcome in ("succeeded", "paid", "refunded"):
        raise ValueError(
            f"money that moved has a provider object: measure it ({measured_by}); "
            f"a record without one is only {' or '.join(allowed)}")
    raise ValueError(f"outcome must be one of {allowed}, not {outcome!r}")


@_lock_retried
def record_refund_outcome(refund, *, actor: str, note: str = "", outcome: str):
    """A person records that a refund billing cannot measure paid nothing
    out. Returns the refund.

    For a pending refund without a provider object (its create never
    answered) that billing stopped measuring: its re-send was rejected
    (``resubmit_rejected``), the provider's idempotence window passed, or
    an older release stopped it (``poll_stopped``). The person looked at the
    provider; nothing is asked. *outcome* is ``failed`` only: the refund
    fails with ``payment.refund_failed`` (``refund_reason``
    ``operator_recorded``) and its amount is refundable again. A payout is
    never recorded on a person's word: money that went back has a provider
    object, measured by :func:`close_stuck_refund` once the refund carries
    it. A review the refund owed clears when nothing else owes it (cleared
    by ``operator``, with *actor* and *note*). A history row on the payment
    (``refund_operator_recorded``, source ``operator``, *actor*, *note*,
    ``provider_status`` the outcome) records who decided and why.

    Raises :class:`RefundNotClosable` with ``not_open`` (final already),
    ``has_provider_object`` (measure it: :func:`close_stuck_refund`) or
    ``not_stopped`` (billing still measures or sends it); ``ValueError``
    without an *actor* or for another *outcome* (``succeeded`` included);
    :class:`PaymentBusy` when its transaction lost a lock wait twice
    (nothing written; call again).
    """
    from .models import Payment, PaymentRefund, RefundStatus

    actor = str(actor or "").strip()
    if not actor:
        raise ValueError("record_refund_outcome needs the actor who read the provider")
    note = str(note or "").strip()
    _recorded_outcome(outcome, REFUND_RECORDED_OUTCOMES, "close_stuck_refund")
    refund_pk = getattr(refund, "pk", refund)
    with transaction.atomic():
        payment_id = PaymentRefund.objects.filter(pk=refund_pk).values_list(
            "payment_id", flat=True).get()
        payment = Payment.objects.select_for_update().get(pk=payment_id)
        row = PaymentRefund.objects.select_for_update().get(pk=refund_pk)
        if row.status != RefundStatus.PENDING:
            raise RefundNotClosable("not_open", f"refund {row.pk} is {row.status}")
        if row.provider_ref:
            raise RefundNotClosable(
                "has_provider_object",
                f"refund {row.pk} has provider object {row.provider_ref}: measure it with "
                "close_stuck_refund")
        if row.poll_gave_up_at is None and row.last_error != REFUND_POLL_STOPPED:
            raise RefundNotClosable("not_stopped", f"billing still measures refund {row.pk}")
        answer = ProviderRefund(provider_ref="", status=outcome, provider_status="",
                                amount_minor=None, reason="operator_recorded")
        _apply_refund(row.pk, answer, source=SOURCE_OPERATOR, by=(actor, note))
        _record_change(payment, payment.status, payment.status, False, REFUND_OPERATOR_RECORDED,
                       SOURCE_OPERATOR, outcome, actor=actor, note=note)
    logger.warning("billing: refund %s of payment %s recorded %s by %s", row.pk, payment_id,
                   outcome, actor)
    return PaymentRefund.objects.get(pk=row.pk)


#: What a person can record about an intent billing cannot measure: only
#: that it was not paid. A payment that took money has a provider object.
PAYMENT_RECORDED_OUTCOMES = ("failed", "cancelled")


@_lock_retried
def record_payment_outcome(payment, *, actor: str, note: str = "", outcome: str):
    """A person records that an intent billing cannot measure was not paid.
    Returns the payment.

    For an open payment without a provider object (its first submit never
    answered) that billing stopped submitting: its re-submit was rejected
    (``resubmit_rejected``) — it is neither re-sent nor expired, and
    :func:`close_stuck_payment` has nothing to measure. The person looked at
    the provider; nothing is asked. *outcome* ``failed`` or ``cancelled``:
    the payment ends so (``status_reason`` ``recorded_by_operator``) with
    ``payment.failed`` and releases its reference claim — the next payer of
    the reference is no longer refused. A paid outcome is never recorded on
    a person's word: a payment that took money has a provider object,
    measured by :func:`close_stuck_payment` / :func:`refresh_payment` once
    the row carries it (a callback naming the payment id ties it). The
    ``resubmit_rejected`` the intent owed clears (cleared by ``operator``,
    with *actor* and *note*); a history row (``operator_recorded``, source
    ``operator``, *actor*, *note*, ``provider_status`` the outcome) records
    who decided and why. The payment row is locked before the claim is
    released, the order every status change takes.

    Raises :class:`PaymentNotClosable` with ``not_open`` (final already),
    ``has_provider_object`` (measure it: :func:`close_stuck_payment`) or
    ``not_stopped`` (billing still submits it, or expires it at its bound);
    ``ValueError`` without an *actor* or for another *outcome*
    (``succeeded`` included); :class:`PaymentBusy` when its transaction lost
    a lock wait twice (nothing written; call again).
    """
    from .models import Payment

    actor = str(actor or "").strip()
    if not actor:
        raise ValueError("record_payment_outcome needs the actor who read the provider")
    note = str(note or "").strip()
    _recorded_outcome(outcome, PAYMENT_RECORDED_OUTCOMES, "close_stuck_payment")
    with transaction.atomic():
        row = Payment.objects.select_for_update().get(pk=getattr(payment, "pk", payment))
        if row.status not in _OPEN:
            raise PaymentNotClosable("not_open", f"payment {row.pk} is {row.status}")
        if row.provider_ref:
            raise PaymentNotClosable(
                "has_provider_object",
                f"payment {row.pk} has provider object {row.provider_ref}: measure it with "
                "close_stuck_payment")
        if row.poll_gave_up_at is None:
            raise PaymentNotClosable("not_stopped", f"billing still submits payment {row.pk}")
        _transition(row, outcome, SOURCE_OPERATOR, "", RECORDED_BY_OPERATOR)
        row.poll_gave_up_at = None
        events = [EVENT_FAILED] + _clear_stop_review(row, SOURCE_OPERATOR, by=(actor, note))
        _record_change(row, row.status, row.status, False, OPERATOR_RECORDED, SOURCE_OPERATOR,
                       outcome, actor=actor, note=note)
        row.save()
        _emit_facts(row, events)
    logger.warning("billing: payment %s recorded %s by %s", row.pk, outcome, actor)
    return row


def attach_provider_object(payment, *, provider_ref: str, actor: str, note: str = ""):
    """A person attaches the provider object of an open payment that lost
    its create answer. Returns the payment.

    For a payment without a provider object whose provider holds one: the
    first submit created it and its answer never came (an intent whose
    re-submit was rejected keeps its reference claimed until then). The
    person found *provider_ref* at the provider; billing measures it
    (``fetch_payment`` through the payment's desk, source ``operator``) and
    attaches nothing it has not measured. The object is tied only when it
    names this payment (``metadata.payment_id`` — also the idempotence key
    every submit sends) and holds the payment's amount and currency. It is
    then applied as ``refresh_payment`` applies a measurement, under the
    payment row lock that a claim release follows (payment, then claim):
    final "not paid" ends the payment and frees its reference, ``succeeded``
    completes it, an open object is polled on the usual path. The
    ``resubmit_rejected`` / ``poll_gave_up`` the payment owed clears
    (``cleared_by: operator``, *actor*, *note*) — the object is known now.
    A history row ``operator_attached`` (source ``operator``, *actor*,
    *note*, ``provider_status``) and a journal row (``operator_attach``,
    the *provider_ref*) record who attached what.

    Raises :class:`PaymentNotClosable` with ``not_open`` (final already),
    ``has_provider_object`` (measure it: :func:`close_stuck_payment`),
    ``unmeasured`` (the provider, the merchant or the desk could not
    answer for it), ``foreign_object`` (it names another payment, none, or
    another account) or ``amount_mismatch`` (another amount or currency);
    ``ValueError`` without an *actor* or a *provider_ref*;
    :class:`ProviderCallInTransaction` inside a caller's transaction.
    """
    from .models import Payment

    actor = str(actor or "").strip()
    if not actor:
        raise ValueError("attach_provider_object needs the actor who found the object")
    provider_ref = str(provider_ref or "").strip()
    if not provider_ref:
        raise ValueError("attach_provider_object needs the provider object's id")
    note = str(note or "").strip()
    _refuse_inside_transaction("attach_provider_object")
    row = Payment.objects.get(pk=getattr(payment, "pk", payment))
    if row.status not in _OPEN:
        raise PaymentNotClosable("not_open", f"payment {row.pk} is {row.status}")
    if row.provider_ref:
        raise PaymentNotClosable(
            "has_provider_object",
            f"payment {row.pk} has provider object {row.provider_ref}: measure it with "
            "close_stuck_payment")

    def refuse(reason: str, detail: str, status: str = ""):
        _journal(row.provider, row, provider_ref, "operator_attach", SOURCE_OPERATOR, None,
                 False, "refused", f"{reason}: {detail} (by {actor})", status)
        raise PaymentNotClosable(reason, detail)

    try:
        merchant = _caller_merchant(row.scope_key)
    except MerchantResolverFailed:
        refuse("unmeasured", "the merchant resolver failed")
    if _desk_changed(row, merchant):
        _desk_mismatch(row.id, SOURCE_OPERATOR)
        refuse("unmeasured", "the merchant's desk differs")
    if merchant is None:
        refuse("unmeasured", "no merchant for the payment's scope")
    _desk_matches(row, SOURCE_OPERATOR)
    try:
        snapshot = get_reference_provider(row.provider).fetch_payment(
            merchant=merchant, provider_ref=provider_ref)
    except (ProviderUnavailable, ProviderNotConfiguredError) as exc:
        refuse("unmeasured", str(exc))
    status = snapshot.provider_status
    if snapshot.provider_ref and snapshot.provider_ref != provider_ref:
        refuse("foreign_object", f"the provider answers for {snapshot.provider_ref}", status)
    if snapshot.payment_id != str(row.pk):
        refuse("foreign_object", f"object {provider_ref} names payment "
                                 f"{snapshot.payment_id or 'none'}", status)
    if snapshot.account_id and str(snapshot.account_id) != str(merchant.account_id):
        refuse("foreign_object", f"object {provider_ref} is another account's", status)
    if snapshot.amount_minor is None or snapshot.amount_minor != row.amount_minor:
        refuse("amount_mismatch", f"object {provider_ref} holds {snapshot.amount_minor}", status)
    if (snapshot.currency or "").upper() != row.currency:
        refuse("amount_mismatch", f"object {provider_ref} is in {snapshot.currency}", status)
    outcome = apply_snapshot(row.pk, replace(snapshot, provider_ref=provider_ref),
                             source=SOURCE_OPERATOR, merchant=merchant, operator=(actor, note))
    if outcome in ("not_open", "has_provider_object", "rejected"):
        refuse("foreign_object" if outcome == "rejected" else outcome,
               f"payment {row.pk} changed while it was measured", status)
    _journal(row.provider, row, provider_ref, "operator_attach", SOURCE_OPERATOR, None, True,
             outcome[:16], f"by {actor}"[:255], status)
    logger.warning("billing: provider object %s attached to payment %s by %s (%s)",
                   provider_ref, row.pk, actor, outcome)
    return Payment.objects.get(pk=row.pk)


# ─── Listing ──────────────────────────────────────────────────────────

ORDERINGS = {
    "created_at", "-created_at", "amount_minor", "-amount_minor",
    "status", "-status", "succeeded_at", "-succeeded_at",
}


def filter_payments(qs, *, status=None, method=None, payer_id=None, created_from=None,
                    created_to=None, min_amount_minor=None, max_amount_minor=None,
                    reference_type=None, reference_key=None, facets=None,
                    needs_review=None, settlement_status=None, ordering="-created_at"):
    """The cabinet's filters. ``facets`` is a list of ``(key, value)``."""
    from .models import PaymentItem, PaymentItemFacet

    if status:
        qs = qs.filter(status__in=list(status))
    if method:
        qs = qs.filter(method__in=list(method))
    if settlement_status:
        qs = qs.filter(settlement_status__in=list(settlement_status))
    if payer_id:
        qs = qs.filter(payer_id=str(payer_id))
    if created_from:
        qs = qs.filter(created_at__gte=created_from)
    if created_to:
        qs = qs.filter(created_at__lt=created_to)
    if min_amount_minor is not None:
        qs = qs.filter(amount_minor__gte=min_amount_minor)
    if max_amount_minor is not None:
        qs = qs.filter(amount_minor__lte=max_amount_minor)
    if needs_review is not None:
        qs = qs.filter(needs_review=bool(needs_review))
    if reference_type or reference_key:
        items = PaymentItem.objects.all()
        if reference_type:
            items = items.filter(reference_type=reference_type)
        if reference_key:
            items = items.filter(reference_key=reference_key)
        qs = qs.filter(pk__in=items.values("payment_id"))
    for key, value in facets or []:
        qs = qs.filter(pk__in=PaymentItemFacet.objects.filter(key=key, value=value).values("payment_id"))
    if ordering not in ORDERINGS:
        ordering = "-created_at"
    return qs.order_by(ordering, "-id")


# ─── Mock driving (prototype posture) ────────────────────────────────


MOCK_OUTCOMES = (
    "succeeded", "failed", "cancelled", "expired", "pending",
    "late_success", "amount_mismatch", "succeeded_silently",
)


def drive_mock(payment, outcome: str) -> str:
    """Move the mock provider's object and deliver its callback.

    ``late_success`` expires the payment (delivered), then succeeds it
    (delivered) — the contradiction a tester must be able to see.
    ``succeeded_silently`` changes the provider side WITHOUT a callback, so
    the polling job is what finds it (a lost webhook).
    """
    from .providers.mock import mock_allowed, set_mock_state

    if payment.provider != "mock" or not mock_allowed():
        raise PaymentError(404, "error.404.payment_not_found")
    if outcome not in MOCK_OUTCOMES:
        raise PaymentError(400, "error.400.mock_outcome_invalid")
    if not payment.provider_ref:
        raise PaymentError(409, "error.409.payment_not_submitted")
    if outcome == "late_success":
        set_mock_state(payment.provider_ref, "expired", reason="expired_on_confirmation")
        _deliver_mock(payment)
        set_mock_state(payment.provider_ref, "succeeded")
        return _deliver_mock(payment)
    if outcome == "amount_mismatch":
        set_mock_state(payment.provider_ref, "succeeded", amount_delta=-1)
        return _deliver_mock(payment)
    if outcome == "succeeded_silently":
        set_mock_state(payment.provider_ref, "succeeded")
        return "silent"
    reason = {"failed": "general_decline", "cancelled": "canceled_by_merchant",
              "expired": "expired_on_confirmation"}.get(outcome, "")
    set_mock_state(payment.provider_ref, outcome, reason=reason)
    return _deliver_mock(payment)


#: What a tester can make the mock provider report about a pending refund.
MOCK_REFUND_OUTCOMES = ("succeeded", "canceled", "pending")


def drive_mock_refund(refund, outcome: str, *, deliver: bool = True) -> str:
    """Move a mock refund at the "provider" and deliver its callback.

    ``deliver=False`` changes the provider side only (a lost callback — or a
    cancellation, about which a real provider may send none): the polling
    job is what finds it.
    """
    from .providers.mock import mock_allowed, set_mock_refund_state

    payment = refund.payment
    if payment.provider != "mock" or not mock_allowed():
        raise PaymentError(404, "error.404.payment_not_found")
    if outcome not in MOCK_REFUND_OUTCOMES:
        raise PaymentError(400, "error.400.mock_outcome_invalid")
    if not refund.provider_ref:
        raise PaymentError(409, "error.409.payment_not_submitted")
    reason = "general_decline" if outcome == "canceled" else ""
    set_mock_refund_state(refund.provider_ref, outcome, reason=reason)
    if not deliver:
        return "silent"
    merchant = resolve_merchant(payment.scope_key)
    result = get_reference_provider("mock").fetch_refund(
        merchant=merchant, provider_ref=refund.provider_ref)
    outcome = _apply_refund(refund.pk, result, source=SOURCE_MOCK)
    _journal("mock", payment, refund.provider_ref, "refund.mock", SOURCE_MOCK, None, True,
             outcome[:16], "", result.provider_status)
    return outcome


def _deliver_mock(payment) -> str:
    from .models import Payment

    payment = Payment.objects.get(pk=payment.pk)
    merchant = resolve_merchant(payment.scope_key)
    provider = get_reference_provider("mock")
    snapshot = provider.fetch_payment(merchant=merchant, provider_ref=payment.provider_ref)
    outcome = apply_snapshot(payment.id, snapshot, source=SOURCE_MOCK, merchant=merchant)
    _journal("mock", payment, payment.provider_ref, "mock", SOURCE_MOCK, None, True,
             outcome[:16], "", snapshot.provider_status)
    return outcome


__all__ = [
    "ALLOWED_TRANSITIONS",
    "CLAIM_IN_PROGRESS",
    "CLAIM_PAID",
    "EVENT_COMPLETED",
    "EVENT_FAILED",
    "EVENT_NEEDS_REVIEW",
    "EVENT_REFUNDED",
    "EVENT_REFUND_FAILED",
    "EVENT_REVIEW_CLEARED",
    "MOCK_OUTCOMES",
    "MOCK_REFUND_OUTCOMES",
    "MerchantResolverFailed",
    "OPERATOR_ATTACHED",
    "OPERATOR_CLOSED",
    "OPERATOR_RECORDED",
    "PAYMENT_RECORDED_OUTCOMES",
    "PaymentBusy",
    "PaymentError",
    "PaymentNotClosable",
    "PaymentScopeProvider",
    "ProviderCallInTransaction",
    "QuoteSet",
    "REASON_PROVIDER_UNCONFIRMED",
    "REFUND_OPERATOR_CLOSED",
    "REFUND_OPERATOR_RECORDED",
    "REFUND_RECORDED_OUTCOMES",
    "RESUBMIT_WINDOW",
    "REVIEW_PRECEDENCE",
    "REVIEW_RESOLUTION",
    "RefundNotClosable",
    "ReviewNotOpen",
    "StaffPaymentScopeProvider",
    "apply_snapshot",
    "can_view_payment",
    "close_stuck_payment",
    "close_stuck_refund",
    "create_payment",
    "decimal_to_minor",
    "drive_mock",
    "drive_mock_refund",
    "filter_payments",
    "funds_captured",
    "get_reference_provider",
    "handle_callback",
    "merchant_unavailable_reason",
    "minor_to_decimal",
    "poll_payments",
    "quote_items",
    "attach_provider_object",
    "record_payment_outcome",
    "record_refund_outcome",
    "record_settlement",
    "refresh_payment",
    "refresh_refund",
    "refund_payment",
    "resolve_return_url",
    "resolve_review",
]
