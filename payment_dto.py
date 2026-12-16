"""DTOs for the reference-payment API (``payment_views.py``)."""

from dataclasses import dataclass, field
from typing import Dict, List, Optional
from uuid import UUID


@dataclass
class PaymentItemRequest:
    """One host reference to pay for.

    Attributes:
        reference_type: A type declared in REFERENCE_TYPES. Example: acme.invoice
        reference_key: The host's id of the reference. Example: 1042
    """

    reference_type: str
    reference_key: str


@dataclass
class PaymentQuoteRequest:
    """Items to price before paying (no payment is created).

    Attributes:
        items: 1..50 distinct references.
    """

    items: List[PaymentItemRequest]


@dataclass
class PaymentCreateRequest:
    """Create (or resume) a payment for one or more references.

    The amount is never taken from the client: every item is quoted on the
    server. ``expected_amount_minor`` is the total the client SHOWED; when
    the fresh quote differs the payment is refused with 409
    ``payment_amount_changed`` and the new numbers, so the payer confirms
    the new total.

    Attributes:
        items: 1..50 distinct references of one recipient.
        method: Payment method offered by the recipient. Example: sbp
        idempotency_key: One key per payment attempt; a retry with the same key returns the same payment. Example: 6b1c0f4e-8a1e-4c67-9b51-0d3c2a4f6e11
        return_url: Where the provider sends the payer back (allowlisted origin or app deep-link prefix).
        expected_amount_minor: The total the client displayed, in minor units.
        confirmation: redirect (a URL to open) or qr (a QR payload to show).
    """

    items: List[PaymentItemRequest]
    method: str
    idempotency_key: str
    return_url: Optional[str] = None
    expected_amount_minor: Optional[int] = None
    confirmation: str = "redirect"


@dataclass
class PaymentItemResponse:
    """One reference a payment pays for, at the quoted amount.

    Attributes:
        reference_type: Host reference type.
        reference_key: Host reference id.
        amount_minor: Quoted amount in minor units.
        description: Host-provided description (payment purpose).
        facets: Host labels for filtering (e.g. which unit the item belongs to).
    """

    reference_type: str
    reference_key: str
    amount_minor: int
    description: str
    facets: Dict[str, str] = field(default_factory=dict)


@dataclass
class PaymentConfirmationResponse:
    """What the payer opens to pay.

    Attributes:
        type: redirect | qr | mobile_application.
        url: The provider page to open (redirect).
        qr_payload: The payload to render as a QR code (qr).
    """

    type: str
    url: Optional[str] = None
    qr_payload: Optional[str] = None


@dataclass
class PaymentResponse:
    """A payment and its measured state.

    ``status`` is the provider's verdict (created, pending, succeeded,
    failed, cancelled, expired); ``settlement_status`` is what the
    reference owner did with the money (pending, settled, needs_review).
    A succeeded payment is not "paid off" until it is settled.
    ``needs_review`` marks a provider answer that contradicted the record
    (``review_reason``: late_success, amount_mismatch, currency_mismatch,
    recipient_mismatch, status_after_success, repeat_reference_payment,
    held_amount_mismatch, desk_unreachable, poll_gave_up, resubmit_rejected,
    late_submit, desk_changed).

    Attributes:
        id: Payment UUID.
        status: Bank status.
        status_reason: Provider's reason for a failure/cancellation, when given.
        settlement_status: Reference owner's settlement result.
        needs_review: A contradiction is waiting for a person.
        review_reason: Why.
        amount_minor: Total in minor units.
        currency: ISO 4217.
        method: Payment method.
        provider: Provider name.
        provider_ref: The provider's payment id (for reconciliation).
        scope_key: The recipient's scope.
        payer_id: Who paid.
        items: What was paid for.
        confirmation: What to open to pay (absent once finished or before the provider answered).
        refunded_minor: Refunded so far.
        test: The recipient's account is a test account.
        simulated: Mock provider; no money moved.
        recipient_name: Who was paid, frozen at creation (payments/options and quotes show the live name). Empty = not recorded.
        desk_ref: The recipient's cash desk the payment went through, frozen at creation; the host's opaque id. Empty = not recorded.
        funds_captured: The provider was measured taking the money (also while in review: the reference is occupied by money). Held for capture is not captured; refunds are in refunded_minor.
        created_at: ISO 8601.
        updated_at: ISO 8601.
        succeeded_at: ISO 8601 when the provider confirmed the money.
        finished_at: ISO 8601 when the payment reached a final status.
    """

    id: UUID
    status: str
    status_reason: str
    settlement_status: str
    needs_review: bool
    review_reason: str
    amount_minor: int
    currency: str
    method: str
    provider: str
    provider_ref: str
    scope_key: str
    payer_id: str
    items: List[PaymentItemResponse]
    confirmation: Optional[PaymentConfirmationResponse]
    refunded_minor: int
    test: bool
    simulated: bool
    recipient_name: str
    desk_ref: str
    funds_captured: bool
    created_at: str
    updated_at: str
    succeeded_at: Optional[str] = None
    finished_at: Optional[str] = None


@dataclass
class PaymentListResponse:
    """A page of payments, newest first unless ``ordering`` says otherwise.

    Attributes:
        results: The page.
        count: Payments matching the filters.
        limit: Page size.
        offset: Page start.
    """

    results: List[PaymentResponse]
    count: int
    limit: int
    offset: int


@dataclass
class PaymentQuoteItemResponse:
    """One item's quote.

    Attributes:
        reference_type: Host reference type.
        reference_key: Host reference id.
        payable: Whether it can be paid now.
        amount_minor: Amount due in minor units (0 when not payable).
        currency: ISO 4217.
        description: Payment purpose.
        reason: Why not payable (host's word), empty when payable.
    """

    reference_type: str
    reference_key: str
    payable: bool
    amount_minor: int
    currency: str
    description: str
    reason: str


@dataclass
class PaymentQuoteResponse:
    """The server's total for a set of items and whether it can be paid online.

    Attributes:
        scope_key: Recipient scope.
        amount_minor: Total due in minor units.
        currency: ISO 4217.
        items: Per-item quotes.
        available: Online payment is possible for this recipient now.
        unavailable_reason: Why not (not_configured, disabled, credentials_missing, ...).
        methods: Methods the recipient offers.
        recipient_name: Who receives the money.
    """

    scope_key: str
    amount_minor: int
    currency: str
    items: List[PaymentQuoteItemResponse]
    available: bool
    unavailable_reason: str
    methods: List[str]
    recipient_name: str


@dataclass
class PaymentOptionsResponse:
    """Whether a scope takes online payments, and how.

    Attributes:
        scope_key: Recipient scope.
        available: Online payment is possible now.
        reason: Why not, when not available.
        methods: Methods offered.
        recipient_name: Who receives the money.
        currency: Settlement currency.
        test: Test account (no real money).
    """

    scope_key: str
    available: bool
    reason: str
    methods: List[str]
    recipient_name: str
    currency: str
    test: bool


@dataclass
class PaymentRefundRequest:
    """Refund (part of) a succeeded payment.

    Attributes:
        idempotency_key: One key per refund; a retry returns the same refund.
        amount_minor: Amount to refund; omitted = everything still refundable.
        reason: Free-text reason kept with the refund.
    """

    idempotency_key: str
    amount_minor: Optional[int] = None
    reason: Optional[str] = None


@dataclass
class PaymentRefundResponse:
    """A refund and its provider status.

    Attributes:
        id: Refund UUID.
        payment_id: The refunded payment.
        amount_minor: Refunded amount.
        status: pending | succeeded | failed.
        provider_ref: The provider's refund id.
        created_at: ISO 8601.
    """

    id: UUID
    payment_id: UUID
    amount_minor: int
    status: str
    provider_ref: str
    created_at: str


@dataclass
class PaymentMockRequest:
    """Drive the mock provider (prototype posture only).

    Attributes:
        outcome: succeeded | failed | cancelled | expired | pending | late_success | amount_mismatch | succeeded_silently
    """

    outcome: str


@dataclass
class PaymentMockResponse:
    """What the mock callback did.

    Attributes:
        outcome: applied | duplicate | stale | review | conflict | silent.
        payment: The payment after the callback.
    """

    outcome: str
    payment: PaymentResponse


@dataclass
class PaymentCallbackResponse:
    """Acknowledgement to the provider (its body is ignored by the provider).

    Attributes:
        status: applied | duplicate | stale | review | conflict | unmatched | rejected | error.
    """

    status: str
