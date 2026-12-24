"""DTOs for the billing API."""

from dataclasses import dataclass, field
from typing import List, Optional
from uuid import UUID


@dataclass
class CreditLotResponse:
    """One live batch of credits — where it came from, when it dies.

    A lot only ever shrinks, so ``credits_remaining`` against
    ``credits_initial`` is how much of this batch is already gone.

    Attributes:
        id: Lot UUID; the same id travels in transaction metadata.
        credits_remaining: Credits still unspent and unreserved.
        credits_initial: Credits the lot was created with.
        source: purchase, subscription, grant, adjustment or hold_release.
        expires_at: ISO 8601 deadline; null = these credits never expire.
        created_at: ISO 8601.
    """

    id: UUID
    credits_remaining: int
    credits_initial: int
    source: str
    expires_at: Optional[str]
    created_at: str


@dataclass
class CreditHoldResponse:
    """A reservation: credits already out of the spendable balance.

    A hold is a real withdrawal, not an overlay — its credits are gone from
    ``balance`` from the moment it is created, and come back only if it is
    released or expires.

    Attributes:
        id: Hold UUID; also the capture/release handle.
        credits: Credits reserved by this hold.
        type: Transaction type the capture will be billed under.
        description: Caller-supplied label carried onto the capture, or null.
        status: held, captured, released or expired.
        expires_at: ISO 8601 deadline expire_holds sweeps; null = never swept.
        created_at: ISO 8601.
    """

    id: UUID
    credits: int
    type: str
    description: Optional[str]
    status: str
    expires_at: Optional[str]
    created_at: str


@dataclass
class CreditDebtResponse:
    """Credits this wallet owes — service given, or money taken back.

    A debt is not a negative balance: the balance still counts the credits
    that exist. It is collected automatically from the next credits that
    arrive, oldest debt first, before they become spendable.

    Attributes:
        id: Debt UUID.
        credits_outstanding: Credits still owed.
        credits_initial: Credits the debt was opened for.
        reason: partial_debit (work served without cover) or clawback
            (a refund arrived after the credits were spent).
        type: Transaction type the settlement is billed under.
        description: What the uncovered charge was, or null.
        created_at: ISO 8601.
    """

    id: UUID
    credits_outstanding: int
    credits_initial: int
    reason: str
    type: str
    description: Optional[str]
    created_at: str


@dataclass
class ExpiringCreditsResponse:
    """The wallet's nearest credit deadline.

    Attributes:
        credits: Credits in the earliest-expiring live lot.
        expires_at: ISO 8601 — when they die.
    """

    credits: int
    expires_at: str


@dataclass
class WalletResponse:
    """Wallet snapshot.

    Attributes:
        user_id: Wallet owner UUID.
        balance: Spendable integer credits — live reservations already out.
        currency: ISO 4217 currency code.
        auto_recharge_enabled: Auto-recharge flag.
        auto_recharge_threshold: Trigger balance.
        auto_recharge_package: Package slug used for top-up.
        low_balance_alert: Alert threshold.
        updated_at: ISO 8601.
        lots: Live lots in spend order — expiring soonest, non-expiring last.
        holds: Open reservations (status=held); settled holds are history.
        expiring_soon: The earliest-expiring live lot; null if none expires.
        debts: Open debts, oldest first — the order they are collected in.
            Empty for the overwhelming majority of wallets.
        debt_outstanding: Total credits owed. The next credits into this
            wallet pay this down before they become spendable, so it is
            what stands between `balance` and what the owner can spend
            next month.
    """

    user_id: UUID
    balance: int
    currency: str
    auto_recharge_enabled: bool
    auto_recharge_threshold: int
    auto_recharge_package: Optional[str]
    low_balance_alert: int
    updated_at: str
    lots: List[CreditLotResponse] = field(default_factory=list)
    holds: List[CreditHoldResponse] = field(default_factory=list)
    expiring_soon: Optional[ExpiringCreditsResponse] = None
    debts: List[CreditDebtResponse] = field(default_factory=list)
    debt_outstanding: int = 0


@dataclass
class WalletUpdateRequest:  # noqa: R004
    auto_recharge_enabled: Optional[bool] = None
    auto_recharge_threshold: Optional[int] = None
    auto_recharge_package: Optional[str] = None
    low_balance_alert: Optional[int] = None


@dataclass
class TransactionResponse:  # noqa: R004
    id: UUID
    type: str
    amount_cents: Optional[int]
    credits_delta: int
    balance_after: int
    description: Optional[str]
    metadata: dict
    created_at: str


@dataclass
class TransactionListResponse:  # noqa: R004
    transactions: List[TransactionResponse] = field(default_factory=list)
    next_cursor: Optional[str] = None
    has_more: bool = False


@dataclass
class PackageResponse:  # noqa: R004
    slug: str
    name: str
    credits: int
    price_cents: int
    currency: str


@dataclass
class PlanResponse:  # noqa: R004
    slug: str
    name: str
    price_cents: int
    currency: str
    monthly_credits_included: int
    storage_limit_bytes: int
    description: str


@dataclass
class CatalogResponse:  # noqa: R004
    packages: List[PackageResponse] = field(default_factory=list)
    plans: List[PlanResponse] = field(default_factory=list)


@dataclass
class CheckoutRequest:
    """Initiate a Stripe Checkout session.

    Attributes:
        package: Credit-package slug (one-time top-up).
        plan: Subscription plan slug (recurring); mutually exclusive with package.
        success_url: Where Stripe redirects on success.
        cancel_url: Where Stripe redirects on cancel.
    """

    package: Optional[str] = None
    plan: Optional[str] = None
    success_url: Optional[str] = None
    cancel_url: Optional[str] = None


@dataclass
class CheckoutResponse:  # noqa: R004
    checkout_url: str
    session_id: str


@dataclass
class SubscriptionResponse:  # noqa: R004
    """The caller's subscription, including the users who have none.

    ``GET /subscription`` answers for every authenticated user, so this
    shape has to be able to say "there is no subscription here" — which is
    what ``is_paid: false`` means. ``plan``/``status`` cannot say it: a
    free-plan row reads ``plan="free", status="active"``, and a client
    that decides from those offers a cancel button to somebody who never
    paid.

    The three booleans are the whole decision, and they are computed
    server-side on purpose: ``is_active`` compares ``current_period_end``
    against the clock, and a client's clock is not the one that bills.

    Attributes:
        plan: Plan slug. ``free`` for an account that never subscribed.
        status: The provider's status, mirrored.
        stripe_subscription_id: The provider object, or null.
        current_period_start: ISO-8601, or null when unknown.
        current_period_end: ISO-8601 renewal/expiry moment, or null.
        cancel_at_period_end: The subscriber has cancelled and service
            runs out at ``current_period_end``. The plan is still owed
            until then — this is not "cancelled", it is "leaving".
        cancelled_at: ISO-8601 moment the cancellation was requested.
        is_paid: There is a provider subscription behind this row (plan is
            not free AND a provider id exists). False for every free
            account. A cancel affordance requires this.
        is_active: The subscription entitles the user right now — an
            entitling status, and not past ``current_period_end``.
    """

    plan: str
    status: str
    stripe_subscription_id: Optional[str]
    current_period_start: Optional[str]
    current_period_end: Optional[str]
    cancelled_at: Optional[str]
    cancel_at_period_end: bool = False
    is_paid: bool = False
    is_active: bool = False


@dataclass
class SubscriptionCancelRequest:
    """Why the subscriber cancels. Ignored while the survey is off.

    Attributes:
        reason: One of the codes in capabilities `cancel_survey.reasons`. Example: no_longer_needed
        comment: Free text; its length is counted after trimming.
        idempotency_key: Optional key of up to 255 characters; a repeat with the same key and answer stores no second answer, and cancels again only if the subscription renews at the provider.
    """

    reason: Optional[str] = ""
    comment: Optional[str] = ""
    idempotency_key: Optional[str] = ""


@dataclass
class CustomerPortalResponse:  # noqa: R004
    portal_url: str


@dataclass
class CreditDebitRequest:
    """Service-to-service debit (transcription/AI charge).

    Attributes:
        idempotency_key: Optional caller-supplied key; retries with the
            same key return the original transaction instead of debiting
            twice.
    """

    user_id: UUID
    credits: int
    type: str
    description: Optional[str] = None
    metadata: Optional[dict] = None
    idempotency_key: Optional[str] = None


@dataclass
class CreditOperationResponse:  # noqa: R004
    transaction_id: UUID
    balance_after: int


@dataclass
class SimulatedCheckoutRequest:
    """Buy a credit package WITHOUT a card. Staff only, enforced server-side.

    Attributes:
        package: Credit-package slug, exactly as the real checkout takes it.
    """

    package: str


@dataclass
class SimulatedCheckoutResponse:  # noqa: R004
    """What the simulated return from the processor produced.

    Attributes:
        transaction_id: The ledger row, which carries `metadata.simulated`.
        credits: Credits granted — the package's, not a number the client chose.
        balance: Wallet balance after the grant.
        session_id: The synthetic checkout-session id the grant was claimed on.
        simulated: Always true. Present so a caller cannot mistake this
            response for a real purchase's.
    """

    transaction_id: Optional[str]
    credits: int
    balance: int
    session_id: str
    simulated: bool = True


@dataclass
class CreditsCapabilities:
    """The credit surfaces this deployment serves.

    Attributes:
        wallet: wallet and wallet/transactions are mounted (BILLING_CREDITS).
        purchases: checkout and checkout/simulate are mounted
            (BILLING_CREDIT_PURCHASES).
    """

    wallet: bool
    purchases: bool


@dataclass
class WebhooksCapabilities:
    """The provider webhooks this deployment receives.

    Attributes:
        stripe: webhooks/stripe is mounted (BILLING_STRIPE_WEBHOOK).
    """

    stripe: bool


@dataclass
class CancelSurveyCapabilities:
    """The survey POST subscription/cancel asks.

    Attributes:
        enabled: The endpoint accepts and stores an answer (CANCEL_SURVEY).
        required: A cancel without a valid reason is refused.
        reasons: The accepted codes in display order; empty while disabled.
        comment_required: An answer needs a comment of comment_min_length.
        comment_min_length: Shortest accepted comment after trimming, in characters; 0 while a comment is not required.
        comment_max_length: Longest accepted comment, counted the same way.
    """

    enabled: bool
    required: bool
    reasons: List[str]
    comment_required: bool
    comment_min_length: int
    comment_max_length: int


@dataclass
class BillingCapabilities:
    """Which billing surfaces this deployment serves. Every key is always present.

    Attributes:
        credits: Wallet and credit purchases.
        webhooks: Provider webhooks.
        internal_api: internal/debit is mounted (BILLING_INTERNAL_API).
        reference_payments: payments/... is mounted (BILLING_REFERENCE_PAYMENTS).
        mock_driver: The mock payment driver answers here: reference payments
            are on and the deployment is in the prototype posture stage.
        cancel_survey: What POST subscription/cancel asks the subscriber.
    """

    credits: CreditsCapabilities
    webhooks: WebhooksCapabilities
    internal_api: bool
    reference_payments: bool
    mock_driver: bool
    cancel_survey: CancelSurveyCapabilities
