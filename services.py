"""Wallet operations and payment-provider integration helpers.

A wallet is a set of :class:`~stapel_billing.models.CreditLot` rows, not a
single integer: credits arrive knowing where they came from and when they
die, and spend walks them **expiring-soonest first** so a subscription
bundle is burned before the non-expiring credits a customer paid cash for.
``Wallet.balance`` is a maintained cache of that walk's total — recomputed
from the lots inside the same ``select_for_update()`` block as every
mutation, so a read path never has to aggregate and a write path can never
leave the two disagreeing.

Reservations (``hold`` → ``capture`` / ``release``) sit in front of the
ledger: a hold really removes the credits from the lots, and the ledger row
is written when the work is actually billed. Anything not billed goes back
into a lot that carries the **original** lot's expiry, because a released
subscription credit that came back non-expiring would be a bundle the
deployment can never reclaim.

The payment backend is pluggable: ``get_provider()`` resolves the
``STAPEL_BILLING["PAYMENT_PROVIDER"]`` dotted path (Stripe by default)
and the checkout/portal/webhook helpers below delegate to it.  Provider
credentials are read lazily at call time — nothing is frozen at import.
"""

from __future__ import annotations

import contextlib
import contextvars
import logging
from uuid import UUID, uuid4, uuid5
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Iterable, Optional

from django.core.exceptions import FieldDoesNotExist, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import F, Q, Sum, Value
from django.db.models.functions import Coalesce
from django.utils import timezone

from stapel_core.comm import emit
from stapel_core.signals import payment_completed, subscription_changed

from . import internal
from .catalog import CREDIT_PACKAGES_BY_SLUG, get_plan, plan_rank, plan_slugs
from .models import (
    CancellationSurvey,
    CreditDebt,
    CreditHold,
    CreditLot,
    DebtReason,
    HoldAllocation,
    HoldStatus,
    LotSource,
    PendingSubscriptionPeriod,
    ProviderGrant,
    StripeWebhookEvent,
    Subscription,
    SubscriptionStatus,
    Transaction,
    TransactionType,
    Wallet,
)
from .providers.base import PaymentProvider, ProviderRejected

logger = logging.getLogger(__name__)


class InsufficientCreditsError(Exception):
    pass


class AccountNotFoundError(Exception):
    """No account matches the reference an operator typed.

    Its own exception rather than ``None``: the one thing a manual grant
    must never do is succeed quietly against nobody, and a caller that has
    to remember to check a return value will one day not.
    """


class AmbiguousAccountError(Exception):
    """More than one account matches — the operator must say which.

    E-mail is not unique in every deployment's user table (case, or a
    soft-deleted row that kept its address). Picking "the first one" would
    put credits on an account nobody named.
    """


class HoldNotFoundError(Exception):
    """No hold with that id. Distinct from "the hold is in the wrong state"."""


class HoldStateError(Exception):
    """The hold exists but has already been captured, released or expired."""


class HoldKeyResolvedError(HoldStateError):
    """This wallet has used that idempotency key, and that hold was captured.

    Raised by :func:`hold` instead of handing back a hold that reserves
    nothing: a captured hold has been billed and its work delivered, so the
    key is spent. A released or expired hold is not — nothing was charged
    and nothing delivered — and :func:`hold` re-arms it under the same key
    instead of raising.

    Carries the captured hold so the caller can decide: a genuine retry of
    an already-finished operation is done (nothing more to do), while a NEW
    operation that happens to reuse the key needs a new key.
    """

    def __init__(self, hold: "CreditHold"):
        self.hold = hold
        self.hold_id = hold.id
        self.status = hold.status
        super().__init__(
            f"idempotency_key {hold.idempotency_key!r} belongs to hold "
            f"{hold.id}, which is {hold.status} — nothing is reserved"
        )


@dataclass(frozen=True)
class DebitResult:
    """What a partial debit actually managed to charge.

    Returned by :func:`debit` only when the caller passes
    ``allow_partial=True`` — the all-or-nothing default still returns the
    ``Transaction``, so nothing that worked on 0.10.0 changes shape.

    ``shortfall`` is the part the wallet could not cover. It is not lost:
    ``debt`` is the :class:`~stapel_billing.models.CreditDebt` row that
    records it, and the next credit into this wallet collects it.
    """

    transaction: Transaction
    requested: int
    debited: int
    shortfall: int
    balance: int
    debt: Optional[CreditDebt] = None

    @property
    def debt_id(self) -> Optional[str]:
        return str(self.debt.id) if self.debt is not None else None

    @property
    def complete(self) -> bool:
        """True when the wallet covered the whole charge."""
        return self.shortfall == 0


@dataclass(frozen=True)
class Affordability:
    """The read-only answer to "would a charge of N go through right now".

    A pre-flight, not a reservation: nothing is locked and nothing is
    written, so two callers can both be told yes and only one of them will
    be right. That is the honest shape of the question — the caller that
    needs the answer to *stay* true takes a :func:`hold`.
    """

    affordable: bool
    balance: int
    requested: int
    shortfall: int


@dataclass(frozen=True)
class ClawbackResult:
    """What a refund/dispute/credit-note clawback recovered.

    ``reclaimed`` came back out of the lots the grant created; ``forgiven``
    had already expired unspent (the deployment took those credits back
    long ago, and charging for them twice would be a second clawback of the
    same credits); ``debt`` is what was already spent and is now owed.
    """

    transaction: Transaction
    requested: int
    reclaimed: int
    forgiven: int
    outstanding: int
    debt: Optional[CreditDebt] = None


def _get_user_model():
    from django.contrib.auth import get_user_model

    return get_user_model()


def get_or_create_wallet(user) -> Wallet:
    wallet, _ = Wallet.objects.get_or_create(user=user)
    return wallet


# ─── Credit lots ────────────────────────────────────────────
#
# Every helper below assumes the caller already holds the wallet's row lock
# (``Wallet.objects.select_for_update()``). That lock — not the ordering of
# the queries — is what serialises two concurrent spends of the last credit.


def _lock_wallet(user) -> Wallet:
    return Wallet.objects.select_for_update().get_or_create(user=user)[0]


def _live_lot_filter(now) -> Q:
    """Lots that can still be spent: unspent and not past their expiry."""
    return Q(credits_remaining__gt=0) & (
        Q(expires_at__isnull=True) | Q(expires_at__gt=now)
    )


def _live_lots_ordered(wallet, *, now):
    """The consumption order: expiring soonest first, non-expiring last.

    ``nulls_last`` is the whole point — a lot with no expiry is the one that
    can afford to wait, so it absorbs whatever the dated lots cannot cover.
    ``created_at`` breaks ties so the walk is deterministic (and so an
    older subscription bundle goes before a newer one with the same deadline).
    """
    return (
        CreditLot.objects.filter(wallet=wallet)
        .filter(_live_lot_filter(now))
        .order_by(F("expires_at").asc(nulls_last=True), "created_at", "id")
    )


def _live_lots(wallet, *, now):
    """The consumption walk, locked: what :func:`debit` actually spends."""
    return _live_lots_ordered(wallet, now=now).select_for_update()


def live_lots(wallet, *, now=None):
    """The wallet's live lots, in the order a debit would spend them.

    The read-only twin of the consumption walk — same ordering, no row lock,
    because a caller that is only *reporting* the lots must not queue behind
    (or in front of) the caller that is spending them. Sharing the ordering
    with the walker is the point: "which credits go first" is the server's
    answer, and a client handed the list in any other order would have to
    guess it back.
    """
    return _live_lots_ordered(wallet, now=now or timezone.now())


def open_holds(wallet):
    """Reservations still holding credits (``status=held``), newest first.

    Captured, released and expired holds are history: their credits are
    either billed or back in the lots, so they say nothing about what this
    wallet can spend right now.
    """
    return CreditHold.objects.filter(wallet=wallet, status=HoldStatus.HELD)


def _live_balance(wallet, *, now) -> int:
    """Sum of the live lots — the truth ``Wallet.balance`` caches."""
    return (
        CreditLot.objects.filter(wallet=wallet)
        .filter(_live_lot_filter(now))
        .aggregate(total=Sum("credits_remaining"))["total"]
        or 0
    )


def _sync_balance(wallet, *, now) -> int:
    """Recompute the cached balance from the lots and persist it.

    Derived rather than incremented: the lot table is the truth, the sum is
    one indexed query under a lock we already hold, and a cache that is
    recomputed cannot slowly drift away from what it claims to summarise.
    """
    balance = _live_balance(wallet, now=now)
    if balance != wallet.balance:
        wallet.balance = balance
        wallet.save(update_fields=["balance", "updated_at"])
    return balance


def _expire_due_lots(wallet, *, now) -> int:
    """Zero this wallet's expired lots, one EXPIRATION row each.

    Runs at the top of every wallet operation as well as from the hourly
    worker: an operation that wrote a ledger row while an expired lot still
    counted would record a ``balance_after`` containing credits the customer
    can no longer spend.
    """
    due = list(
        CreditLot.objects.select_for_update()
        .filter(wallet=wallet, credits_remaining__gt=0, expires_at__lte=now)
        .order_by("expires_at", "created_at", "id")
    )
    if not due:
        return 0
    # ``_live_balance`` already excludes every lot in *due*, so adding them
    # back gives the balance as it stood before this sweep — the number the
    # first EXPIRATION row steps down from.
    running = _live_balance(wallet, now=now) + sum(lot.credits_remaining for lot in due)
    expired_total = 0
    for lot in due:
        amount = lot.credits_remaining
        lot.credits_remaining = 0
        lot.save(update_fields=["credits_remaining"])
        expired_total += amount
        running -= amount
        Transaction.objects.create(
            wallet=wallet,
            lot=lot,
            type=TransactionType.EXPIRATION,
            amount_cents=None,
            credits_delta=-amount,
            balance_after=running,
            description=f"Credits expired ({lot.get_source_display()})",
            metadata={
                "lot_id": str(lot.id),
                "source": lot.source,
                "expires_at": lot.expires_at.isoformat(),
            },
        )
    _sync_balance(wallet, now=now)
    logger.info(
        "expired %s credit(s) in %s lot(s) on wallet %s",
        expired_total,
        len(due),
        wallet.id,
    )
    return expired_total


def _consume_lots(wallet, credits: int, *, now) -> list[tuple[CreditLot, int]]:
    """Take *credits* out of the live lots, expiring-first. Raises when short.

    The shortfall is measured against the lots, never against the cached
    balance: the lots are what will actually be decremented, so they are what
    the refusal has to be true about.
    """
    lots = list(_live_lots(wallet, now=now))
    available = sum(lot.credits_remaining for lot in lots)
    if available < credits:
        raise InsufficientCreditsError(f"balance={available} < required={credits}")
    taken: list[tuple[CreditLot, int]] = []
    outstanding = credits
    for lot in lots:
        if outstanding <= 0:
            break
        amount = min(outstanding, lot.credits_remaining)
        lot.credits_remaining -= amount
        lot.save(update_fields=["credits_remaining"])
        taken.append((lot, amount))
        outstanding -= amount
    return taken


def _consumption_metadata(taken: list[tuple[CreditLot, int]]) -> list[dict]:
    return [{"lot_id": str(lot.id), "credits": amount} for lot, amount in taken]


def _single_lot(taken: list[tuple[CreditLot, int]]) -> Optional[CreditLot]:
    """The one lot the operation touched, or None when it spanned several."""
    return taken[0][0] if len(taken) == 1 else None


def _transaction_by_idempotency_key(wallet, key: str) -> Optional[Transaction]:
    """The row a previous call with this key wrote, or None.

    Reads the indexed ``Transaction.idempotency_key`` column first. Rows
    written before 0.11.0 carry the key only in ``metadata``, so the JSON
    lookup stays as a second query — expand-only: the new column is a
    double-write, not a replacement, and the old spelling keeps answering
    until a host has backfilled it and turned
    ``STAPEL_BILLING["LEGACY_IDEMPOTENCY_JSON_LOOKUP"]`` off.

    The JSON half is the one the audit flagged: unindexed, it scans the
    wallet's whole transaction history on every charge, and that history
    only ever grows.
    """
    existing = Transaction.objects.filter(wallet=wallet, idempotency_key=key).first()
    if existing is not None:
        return existing
    from .conf import legacy_idempotency_json_lookup

    if not legacy_idempotency_json_lookup():
        return None
    return Transaction.objects.filter(
        wallet=wallet, metadata__idempotency_key=key
    ).first()


# ─── Debts (credits owed, not credits held) ─────────────────


def open_debts(wallet):
    """This wallet's uncollected debts, oldest first — the collection order.

    Oldest-first because a debt is not a fine: the deployment took the risk
    in the order the charges arrived, and settling the newest first would
    leave the oldest one outstanding forever on a wallet that is topped up
    in small amounts.
    """
    return CreditDebt.objects.filter(
        wallet=wallet, settled_at__isnull=True, credits_outstanding__gt=0
    ).order_by("created_at", "id")


def outstanding_debt(wallet) -> int:
    """Total credits this wallet owes. 0 for the overwhelming majority."""
    return (
        open_debts(wallet).aggregate(total=Sum("credits_outstanding"))["total"] or 0
    )


def _clean_metadata(metadata: Optional[dict]) -> dict:
    """A copy without the caller's retry key.

    Copying ``idempotency_key`` onto a row the caller did not ask for would
    make the duplicate lookup in :func:`credit` / :func:`debit` find a
    settlement row and short-circuit a real charge.
    """
    return {k: v for k, v in (metadata or {}).items() if k != "idempotency_key"}


def _open_debt(
    wallet,
    *,
    credits: int,
    reason: str,
    type: str,
    description: Optional[str] = None,
    metadata: Optional[dict] = None,
    idempotency_key: Optional[str] = None,
) -> CreditDebt:
    """Record credits consumed without cover. Caller holds the wallet lock."""
    debt = CreditDebt.objects.create(
        wallet=wallet,
        credits_initial=credits,
        credits_outstanding=credits,
        reason=reason,
        type=type,
        description=description,
        metadata=_clean_metadata(metadata),
        idempotency_key=idempotency_key or "",
    )
    logger.warning(
        "wallet %s owes %s credit(s) (%s, debt %s)",
        wallet.id,
        credits,
        reason,
        debt.id,
    )
    return debt


def _settle_debts(wallet, *, now) -> int:
    """Collect what this wallet owes out of its live lots, oldest debt first.

    Runs inside :func:`credit`, under the same row lock: credits that arrive
    on a wallet with an outstanding debt are not spendable credits yet, and
    a collection that happened on a later, separate lock could be raced by
    the spend it exists to prevent.

    Each collection is a real debit — it walks the lots expiring-soonest
    first like any other spend and writes its own ledger row — so the debt
    is repaid with the credits that were about to die rather than with the
    ones the customer paid cash for.
    """
    debts = list(open_debts(wallet).select_for_update())
    if not debts:
        return 0
    collected = 0
    for debt in debts:
        available = _live_balance(wallet, now=now)
        if available <= 0:
            break
        amount = min(debt.credits_outstanding, available)
        taken = _consume_lots(wallet, amount, now=now)
        balance = _sync_balance(wallet, now=now)
        debt.credits_outstanding -= amount
        fields = ["credits_outstanding"]
        if debt.credits_outstanding <= 0:
            debt.settled_at = now
            fields.append("settled_at")
        debt.save(update_fields=fields)
        Transaction.objects.create(
            wallet=wallet,
            lot=_single_lot(taken),
            type=debt.type,
            amount_cents=None,
            credits_delta=-amount,
            balance_after=balance,
            description=debt.description or f"Debt settlement ({debt.reason})",
            metadata={
                **_clean_metadata(debt.metadata),
                "debt_id": str(debt.id),
                "debt_settlement": True,
                "debt_reason": debt.reason,
                "lots": _consumption_metadata(taken),
            },
        )
        collected += amount
        logger.info(
            "collected %s credit(s) against debt %s on wallet %s (%s left)",
            amount,
            debt.id,
            wallet.id,
            debt.credits_outstanding,
        )
    return collected


def _refund_allocations(hold: CreditHold, credits: int) -> int:
    """Hand *credits* back, newest allocation first, preserving lot expiry.

    Newest-first because consumption was expiring-first: what a partial
    capture actually used should be charged to the credits that were closest
    to dying, so the refund comes off the other end of the same walk.

    The credits come back as fresh ``hold_release`` lots carrying the source
    lot's ``expires_at`` rather than by topping the original lot back up: a
    lot that could go back up would no longer be a truthful record of what
    was alive when. A lot whose deadline has since passed is recreated
    already dead, and the expiry sweep turns it into an EXPIRATION row —
    credits that ran out the clock while reserved are gone, not renewed.
    """
    allocations = list(
        hold.allocations.select_related("lot").order_by("-created_at", "-id")
    )
    outstanding = credits
    for alloc in allocations:
        if outstanding <= 0:
            break
        amount = min(outstanding, alloc.credits)
        if amount <= 0:
            continue
        CreditLot.objects.create(
            wallet_id=hold.wallet_id,
            source=LotSource.HOLD_RELEASE,
            credits_initial=amount,
            credits_remaining=amount,
            expires_at=alloc.lot.expires_at,
            # Returned credits stay attributable to the grant that created
            # them: a refund of that grant reclaims them, and a merge that
            # forfeits grants forfeits them too.
            granting_transaction_id=alloc.lot.granting_transaction_id,
        )
        alloc.credits -= amount
        alloc.save(update_fields=["credits"])
        outstanding -= amount
    return credits - outstanding


@transaction.atomic
def credit(
    *,
    user,
    credits: int,
    type: str,
    source: str,
    description: Optional[str] = None,
    amount_cents: Optional[int] = None,
    metadata: Optional[dict] = None,
    expires_at=None,
    idempotency_key: Optional[str] = None,
    settle_debts: bool = True,
) -> Transaction:
    """Add credits to a user's wallet as one lot, plus its ledger row.

    *source* is required (``LotSource``): a lot that cannot say where it came
    from cannot be reasoned about later — "which of these expire, and which
    did the customer pay cash for" is exactly the question a single balance
    could not answer, so the answer is not allowed to default.

    *expires_at* is the moment the lot dies (``None`` = never). Pass the
    subscription's ``current_period_end`` for plan bundles; leave it None for
    purchased packages.

    When *idempotency_key* is given, a duplicate call (same key, same
    wallet) short-circuits and returns the original transaction without
    granting again — safe under at-least-once service-to-service retries.
    The key is stored on the indexed ``Transaction.idempotency_key`` column
    and, for compatibility with readers written against 0.10.0, mirrored
    into ``Transaction.metadata["idempotency_key"]``.

    Credits landing on a wallet that owes credits are collected against the
    outstanding :class:`~stapel_billing.models.CreditDebt` rows first,
    oldest debt first, inside the same lock (*settle_debts*, on by
    default): a top-up on an indebted wallet is repayment before it is
    spending money.
    """
    if credits <= 0:
        raise ValueError("credits must be positive")
    now = timezone.now()
    if expires_at is not None and expires_at <= now:
        # Granting credits that are already dead is a caller bug, and a
        # silently-zero grant is the worst way to find out about it.
        raise ValueError("expires_at must be in the future")
    wallet = _lock_wallet(user)
    if idempotency_key:
        # The wallet row is locked above, so concurrent duplicates
        # serialize here and the second caller sees the first's row.
        existing = _transaction_by_idempotency_key(wallet, idempotency_key)
        if existing is not None:
            logger.info(
                "credit short-circuited by idempotency_key=%s (txn %s)",
                idempotency_key,
                existing.id,
            )
            return existing
    _expire_due_lots(wallet, now=now)
    lot = CreditLot.objects.create(
        wallet=wallet,
        source=source,
        credits_initial=credits,
        credits_remaining=credits,
        expires_at=expires_at,
    )
    balance = _sync_balance(wallet, now=now)
    metadata = dict(metadata or {})
    if idempotency_key:
        metadata["idempotency_key"] = idempotency_key
    txn = Transaction.objects.create(
        wallet=wallet,
        lot=lot,
        type=type,
        amount_cents=amount_cents,
        credits_delta=credits,
        balance_after=balance,
        description=description,
        metadata=metadata,
        idempotency_key=idempotency_key or "",
    )
    lot.granting_transaction = txn
    lot.save(update_fields=["granting_transaction"])
    if settle_debts:
        # After the grant row, so the ledger reads in the order it happened:
        # the credits arrived, then the debt took its share of them.
        _settle_debts(wallet, now=now)
    return txn


def resolve_account(reference: str):
    """Find the account an operator named — by primary key or by e-mail.

    One resolver for every manual path (the management command, the admin
    action, a host's own tooling), because "which account did that grant
    land on" must have exactly one answer however the grant was made.

    Raises :class:`AccountNotFoundError` when nothing matches and
    :class:`AmbiguousAccountError` when more than one does. Neither is a
    return value: a grant that silently lands on nobody, or on the wrong
    one of two rows, is the failure this function exists to make loud.
    """
    User = _get_user_model()
    ref = (reference or "").strip()
    if not ref:
        raise AccountNotFoundError("no account reference given")

    # Primary key first. Tried inside a try/except rather than by shape
    # (UUID? int?) because the user model's pk type is the host's choice,
    # and a lookup that guesses wrong for a host is a lookup that cannot
    # find that host's accounts at all.
    try:
        found = User.objects.filter(pk=ref).first()
    except (ValueError, TypeError, ValidationError):
        found = None
    if found is not None:
        return found

    email_field = getattr(User, "EMAIL_FIELD", "email")
    try:
        User._meta.get_field(email_field)
    except FieldDoesNotExist:
        # A user model with no e-mail column: the pk is the only handle
        # there is, and saying so beats a crash inside a filter().
        raise AccountNotFoundError(
            f"no account with id {ref!r} (this user model has no "
            f"{email_field!r} field to look up by)"
        ) from None
    matches = list(User.objects.filter(**{f"{email_field}__iexact": ref})[:2])
    if not matches:
        raise AccountNotFoundError(f"no account matches {ref!r}")
    if len(matches) > 1:
        raise AmbiguousAccountError(
            f"{ref!r} matches more than one account — name it by id instead"
        )
    return matches[0]


def grant_credits(
    *,
    user,
    credits: int,
    reason: str,
    actor: str,
    idempotency_key: Optional[str] = None,
    expires_at=None,
    metadata: Optional[dict] = None,
) -> Transaction:
    """Put credits on an account by hand, with the audit trail that makes it OK.

    The ONE entry point for a manual grant — the management command and the
    admin action both come through here — so that every hand-made credit
    row in the ledger has the same shape and the same three facts on it:
    how many, why, and who.

    * *reason* is required and non-empty. A credit adjustment nobody can
      explain later is exactly the row an audit stops on.
    * *actor* is required: the person or process that decided. An e-mail, a
      user id, a script name — whatever identifies them in this deployment.
    * *idempotency_key*, when given, makes the grant safe to repeat: the
      same key on the same wallet returns the original transaction and
      moves nothing. Without one, two runs are two grants — which is also
      correct, because "grant them another 100" is a real instruction.

    The lot never expires (:data:`~stapel_billing.models.LotSource.ADJUSTMENT`):
    a manual grant has no billing period behind it, so there is no honest
    deadline to give it. Pass *expires_at* to say otherwise.

    Raises ``ValueError`` on a non-positive amount, a missing reason or a
    missing actor — the three ways a grant goes silently wrong.
    """
    if user is None:
        raise AccountNotFoundError("grant_credits needs an account")
    try:
        amount = int(credits)
    except (TypeError, ValueError):
        raise ValueError(f"credits must be a whole number, got {credits!r}") from None
    if amount <= 0:
        # Explicitly including 0: "grant nothing" is never what an operator
        # meant, and a no-op that reports success is how a person walks away
        # believing an account was topped up.
        raise ValueError(f"credits must be positive, got {amount}")
    explanation = (reason or "").strip()
    if not explanation:
        raise ValueError("reason is required — it is written onto the ledger row")
    who = (actor or "").strip()
    if not who:
        raise ValueError("actor is required — a grant nobody signed is not auditable")

    row_metadata = dict(metadata or {})
    row_metadata.update(
        {
            "manual_grant": True,
            # Kept for readers written against the 0.13.0 admin action,
            # which is where every manual grant came from until now.
            "admin_grant": True,
            "reason": explanation,
            "actor": who,
            "granted_by": who,
        }
    )
    txn = credit(
        user=user,
        credits=amount,
        type=TransactionType.ADJUSTMENT,
        source=LotSource.ADJUSTMENT,
        expires_at=expires_at,
        description=f"Manual grant by {who}: {explanation}"[:255],
        metadata=row_metadata,
        idempotency_key=idempotency_key or None,
    )
    logger.info(
        "manual grant: %s credit(s) to wallet %s by %s (txn %s, key %s)",
        amount,
        txn.wallet_id,
        who,
        txn.id,
        idempotency_key or "-",
    )
    return txn


@transaction.atomic
def debit(
    *,
    user,
    credits: int,
    type: str,
    description: Optional[str] = None,
    metadata: Optional[dict] = None,
    idempotency_key: Optional[str] = None,
    allow_partial: bool = False,
):
    """Deduct credits from a user's wallet.  Raises InsufficientCreditsError.

    Spends the lots expiring-soonest first, so credits die used rather than
    unused. The per-lot split is recorded on
    ``Transaction.metadata["lots"]``; ``Transaction.lot`` names the lot
    directly when the debit came out of exactly one.

    When *idempotency_key* is given, a duplicate call (same key, same
    wallet) short-circuits and returns the original transaction without
    debiting again — safe under at-least-once service-to-service retries.
    The key is stored on the indexed ``Transaction.idempotency_key`` column
    and mirrored into ``Transaction.metadata["idempotency_key"]``.

    *allow_partial* changes the shape of the answer, and only when asked:

    * ``False`` (the default, unchanged): all-or-nothing. The wallet either
      covers the whole charge or ``InsufficientCreditsError`` is raised and
      nothing moves. Returns the :class:`Transaction`.
    * ``True``: charge what the wallet has, record the rest as a
      :class:`~stapel_billing.models.CreditDebt`, and return a
      :class:`DebitResult` describing both halves. For the consumer that
      has already done the work and is choosing between "serve it free and
      forget" and "serve it and remember what is owed" — the first is what
      an all-or-nothing debit forced, and free service that nothing records
      is indistinguishable from a bug.

    A partial debit always writes a ledger row, even when the wallet had
    nothing at all (``credits_delta = 0``): the charge happened, the ledger
    is where charges are, and a debt with no transaction pointing at it
    would be a number nobody can trace back to the work that caused it.
    """
    if credits <= 0:
        raise ValueError("credits must be positive")
    now = timezone.now()
    wallet = _lock_wallet(user)
    if idempotency_key:
        # The wallet row is locked above, so concurrent duplicates
        # serialize here and the second caller sees the first's row.
        existing = _transaction_by_idempotency_key(wallet, idempotency_key)
        if existing is not None:
            logger.info(
                "debit short-circuited by idempotency_key=%s (txn %s)",
                idempotency_key,
                existing.id,
            )
            return _replay_debit(wallet, existing, credits) if allow_partial else existing
    _expire_due_lots(wallet, now=now)
    if internal.meter_only(user):
        # One of ours. The row is written, the lots are not touched, and no
        # debt is opened — see stapel_billing.internal for why the row is
        # written at all. Placed AFTER the idempotency short-circuit so a
        # retry behaves the same way it does for a paying account, and
        # after the expiry sweep so the balance it reports is the live one.
        return _meter_only_debit(
            wallet,
            credits=credits,
            type=type,
            description=description,
            metadata=metadata,
            idempotency_key=idempotency_key,
            allow_partial=allow_partial,
            now=now,
        )
    if allow_partial:
        chargeable = min(credits, _live_balance(wallet, now=now))
    else:
        chargeable = credits
    taken = _consume_lots(wallet, chargeable, now=now) if chargeable else []
    balance = _sync_balance(wallet, now=now)
    metadata = dict(metadata or {})
    if idempotency_key:
        metadata["idempotency_key"] = idempotency_key
    metadata["lots"] = _consumption_metadata(taken)
    shortfall = credits - chargeable
    debt = None
    if shortfall:
        metadata["partial"] = True
        metadata["requested_credits"] = credits
        metadata["shortfall"] = shortfall
    txn = Transaction.objects.create(
        wallet=wallet,
        lot=_single_lot(taken),
        type=type,
        amount_cents=None,
        credits_delta=-chargeable,
        balance_after=balance,
        description=description,
        metadata=metadata,
        idempotency_key=idempotency_key or "",
    )
    if shortfall:
        debt = _open_debt(
            wallet,
            credits=shortfall,
            reason=DebtReason.PARTIAL_DEBIT,
            type=type,
            description=description,
            metadata=metadata,
            idempotency_key=idempotency_key,
        )
        debt.transaction = txn
        debt.save(update_fields=["transaction"])
        txn.metadata["debt_id"] = str(debt.id)
        txn.save(update_fields=["metadata"])
    if not allow_partial:
        return txn
    return DebitResult(
        transaction=txn,
        requested=credits,
        debited=chargeable,
        shortfall=shortfall,
        balance=balance,
        debt=debt,
    )


def _meter_only_debit(
    wallet,
    *,
    credits: int,
    type: str,
    description: Optional[str],
    metadata: Optional[dict],
    idempotency_key: Optional[str],
    allow_partial: bool,
    now,
):
    """Record an internal account's spend at zero cost.

    The row keeps its type, description and metadata — everything a usage
    report reads — and carries ``credits_delta = 0`` plus the marker and the
    waived amount. Nothing is consumed, so ``lots`` is empty and there is
    nothing to open a debt against.

    The return shape matches what a charged debit would have returned for
    the same arguments, so no caller needs to know which branch it got:
    ``allow_partial`` callers get a :class:`DebitResult` whose ``shortfall``
    is **0**. A waived charge is not a shortfall — reporting one would put
    the run into the "we served this for free by accident" log the
    shortfall exists to raise.
    """
    balance = _live_balance(wallet, now=now)
    row_metadata = internal.mark(metadata, credits=credits)
    if idempotency_key:
        row_metadata["idempotency_key"] = idempotency_key
    row_metadata["lots"] = []
    txn = Transaction.objects.create(
        wallet=wallet,
        lot=None,
        type=type,
        amount_cents=None,
        credits_delta=0,
        balance_after=balance,
        description=description,
        metadata=row_metadata,
        idempotency_key=idempotency_key or "",
    )
    logger.info(
        "debit waived for internal wallet %s: %s credit(s) metered at zero "
        "cost (txn %s)",
        wallet.id,
        credits,
        txn.id,
    )
    if not allow_partial:
        return txn
    return DebitResult(
        transaction=txn,
        requested=credits,
        debited=0,
        shortfall=0,
        balance=balance,
        debt=None,
    )


def _replay_debit(wallet, txn: Transaction, requested: int) -> DebitResult:
    """Rebuild the :class:`DebitResult` a short-circuited retry already got.

    The retry must be told the same thing the first call was told —
    including that part of it went on the slate — or a consumer that
    retries will report a shortfall it never saw and bill it twice.
    """
    debited = -txn.credits_delta
    metadata = txn.metadata or {}
    if internal.was_waived(metadata):
        # A waived row has credits_delta 0 and no debt, so the generic
        # arithmetic below would read the whole charge back as a shortfall
        # and hand the retry a failure the first call never saw.
        waived = metadata.get(internal.WAIVED)
        original = waived if isinstance(waived, int) and not isinstance(waived, bool) else requested
        return DebitResult(
            transaction=txn,
            requested=original,
            debited=0,
            shortfall=0,
            balance=txn.balance_after,
            debt=None,
        )
    original = metadata.get("requested_credits")
    if not isinstance(original, int) or isinstance(original, bool):
        original = requested if requested is not None else debited
    debt = CreditDebt.objects.filter(transaction=txn).first()
    return DebitResult(
        transaction=txn,
        requested=original,
        debited=debited,
        shortfall=max(original - debited, 0),
        balance=txn.balance_after,
        debt=debt,
    )


def can_afford(*, user=None, wallet=None, credits: int) -> Affordability:
    """Would a debit or hold of *credits* go through right now? Read-only.

    No lock, no row written, nothing reserved — the pre-flight consumers
    were previously forced to fake by taking a real :func:`hold` and
    releasing it. That probe was not free: every probe fragmented the lots
    (a release returns credits as a NEW ``hold_release`` lot), so a service
    that checked affordability on each request grew its customers' lot
    tables without bound and slowed down every subsequent spend.

    Answers from the lots rather than ``Wallet.balance``: the lots are what
    a debit will actually walk, and lots whose deadline has passed but
    which the expiry sweep has not reached yet still count in the cached
    balance. This is the same "available" number :func:`debit` measures its
    refusal against.

    Concurrency is the caller's to reason about: two callers can both be
    told yes. That is inherent in a question asked without a lock — the
    caller that needs the answer to stay true takes a hold.
    """
    if credits <= 0:
        raise ValueError("credits must be positive")
    if wallet is None:
        if user is None:
            raise ValueError("can_afford needs either user or wallet")
        # Deliberately not get_or_create: a read must not write.
        wallet = Wallet.objects.filter(user=user).first()
    balance = _live_balance(wallet, now=timezone.now()) if wallet is not None else 0
    subject = user if user is not None else getattr(wallet, "user", None)
    if internal.meter_only(subject):
        # The pre-flight has to agree with the charge. If the debit is going
        # to be waived, a gate that answers "cannot afford it" from the same
        # empty wallet would trim or refuse the work before the waiver ever
        # got the chance to apply — which is exactly the shape that made a
        # staff account at zero credits untestable.
        return Affordability(
            affordable=True, balance=balance, requested=credits, shortfall=0
        )
    return Affordability(
        affordable=balance >= credits,
        balance=balance,
        requested=credits,
        shortfall=max(credits - balance, 0),
    )


# ─── Reservations (hold / capture / release) ────────────────


@transaction.atomic
def hold(
    *,
    user,
    credits: int,
    type: str,
    idempotency_key: str,
    description: Optional[str] = None,
    metadata: Optional[dict] = None,
    expires_at=None,
) -> CreditHold:
    """Reserve credits before doing work whose real cost is not known yet.

    The credits leave the lots immediately — a reservation that only existed
    as an aggregate ("balance minus open holds") would be recomputed by every
    caller and defended by none. No ledger row is written: nothing has been
    billed yet. :func:`capture` writes the charge, :func:`release` gives the
    credits back.

    *idempotency_key* is required and unique per wallet, so a retried request
    reserves once. *expires_at* defaults to
    ``STAPEL_BILLING["HOLD_DEFAULT_TTL_SECONDS"]`` from now — a pipeline that
    dies between hold and answer must not lock a customer's credits forever.

    What the key's existing hold does depends on its status:

    * ``held`` — the short-circuit: the open hold is returned, nothing new
      is reserved.
    * ``released`` / ``expired`` — nothing was charged and nothing delivered,
      so the key is not spent. The row is re-armed in place: fresh
      allocations out of the live lots, a fresh deadline, ``held`` again.
      A host that reserves, fails before settling, gives the credits back
      and retries would otherwise find its key dead forever.
    * ``captured`` — billed and delivered; raises
      :class:`HoldKeyResolvedError` rather than answering "reserved" with an
      empty reservation and pushing the failure to the capture.

    Every branch is decided under the wallet's row lock, the same lock
    :func:`capture` and :func:`release` take, so two re-arms racing on one
    released row serialise: the second sees ``held`` and short-circuits.
    """
    if credits <= 0:
        raise ValueError("credits must be positive")
    if not idempotency_key:
        raise ValueError("idempotency_key is required")
    now = timezone.now()
    wallet = _lock_wallet(user)
    existing = CreditHold.objects.filter(
        wallet=wallet, idempotency_key=idempotency_key
    ).first()
    if existing is not None:
        if existing.status == HoldStatus.CAPTURED:
            logger.warning(
                "hold idempotency_key=%s belongs to hold %s, which is captured — "
                "the key is spent",
                idempotency_key,
                existing.id,
            )
            raise HoldKeyResolvedError(existing)
        if existing.status == HoldStatus.HELD:
            logger.info(
                "hold short-circuited by idempotency_key=%s (hold %s)",
                idempotency_key,
                existing.id,
            )
            return existing
    if expires_at is None:
        from .conf import hold_default_ttl_seconds

        ttl = hold_default_ttl_seconds()
        expires_at = now + timedelta(seconds=ttl) if ttl else None
    _expire_due_lots(wallet, now=now)
    waived = internal.meter_only(user)
    if waived:
        # A reservation that reserves nothing, on purpose: the credits are
        # not going to be spent, so taking them out of the lots would fail
        # on an empty wallet for no benefit. ``credits`` is 0 so that the
        # arithmetic in capture() and release() — both of which reason from
        # this number against the allocations — stays true with no
        # allocations at all; what it WOULD have cost is on the metadata.
        metadata = internal.mark(metadata, credits=credits)
        credits = 0
    taken = _consume_lots(wallet, credits, now=now) if credits else []
    if existing is not None:
        # released / expired: re-arm the same row so the unique key stands.
        # Its allocations were refunded down to zero on release; they are
        # replaced, not appended to, so the hold describes this reservation.
        logger.info(
            "hold re-armed by idempotency_key=%s (hold %s was %s)",
            idempotency_key,
            existing.id,
            existing.status,
        )
        existing.allocations.all().delete()
        existing.credits = credits
        existing.type = type
        existing.description = description
        existing.metadata = metadata or {}
        existing.status = HoldStatus.HELD
        existing.expires_at = expires_at
        existing.resolved_at = None
        existing.save(
            update_fields=[
                "credits", "type", "description", "metadata",
                "status", "expires_at", "resolved_at",
            ]
        )
        held = existing
    else:
        held = CreditHold.objects.create(
            wallet=wallet,
            credits=credits,
            type=type,
            description=description,
            metadata=metadata or {},
            idempotency_key=idempotency_key,
            status=HoldStatus.HELD,
            expires_at=expires_at,
        )
    HoldAllocation.objects.bulk_create(
        [
            HoldAllocation(hold=held, lot=lot, credits=amount)
            for lot, amount in taken
        ]
    )
    _sync_balance(wallet, now=now)
    return held


def _load_hold_for_update(hold_id) -> tuple[CreditHold, Wallet]:
    """Lock the wallet, then re-read the hold under that lock.

    The wallet row is the module's single serialisation point; reading the
    hold's status before taking it would let two capture deliveries both see
    ``held``.
    """
    held = CreditHold.objects.filter(pk=hold_id).first()
    if held is None:
        raise HoldNotFoundError(f"no credit hold {hold_id}")
    wallet = Wallet.objects.select_for_update().get(pk=held.wallet_id)
    held.refresh_from_db()
    return held, wallet


def _settle(held: CreditHold, status: str, *, now) -> None:
    held.status = status
    held.resolved_at = now
    held.save(update_fields=["status", "resolved_at"])


@transaction.atomic
def capture(
    *,
    hold_id,
    actual_credits: Optional[int] = None,
    description: Optional[str] = None,
    metadata: Optional[dict] = None,
) -> Transaction:
    """Bill a hold for what the work actually cost, and write the ledger row.

    *actual_credits* defaults to the full reserved amount. Less than that
    refunds the difference lot-by-lot with the original expiry intact; more
    takes the extra out of the live lots and may raise
    :class:`InsufficientCreditsError` — the caller decides whether to cap at
    the reserved amount instead.

    Idempotent through the hold: a second capture of an already-captured hold
    returns the charge that was written the first time.
    """
    now = timezone.now()
    held, wallet = _load_hold_for_update(hold_id)
    if held.status == HoldStatus.CAPTURED:
        txn = Transaction.objects.filter(
            wallet=wallet, metadata__hold_id=str(held.id)
        ).first()
        if txn is not None:
            logger.info("capture short-circuited: hold %s already captured", held.id)
            return txn
        raise HoldStateError(
            f"hold {held.id} is captured but its charge row is missing"
        )
    if held.status != HoldStatus.HELD:
        raise HoldStateError(f"hold {held.id} is {held.status}, not held")
    actual = held.credits if actual_credits is None else int(actual_credits)
    if actual < 0:
        raise ValueError("actual_credits must not be negative")
    if internal.was_waived(held.metadata):
        # The hold reserved nothing (see hold()), so the real cost the
        # caller is reporting must not be taken out of the lots here — that
        # would charge an internal account at capture time for the credits
        # the hold deliberately did not take. The row is written at zero
        # with what the work would have cost recorded on it, which is the
        # same shape a waived debit writes.
        return _meter_only_capture(
            held, wallet, actual=actual, description=description,
            metadata=metadata, now=now,
        )
    _expire_due_lots(wallet, now=now)
    extra_taken: list[tuple[CreditLot, int]] = []
    if actual > held.credits:
        extra_taken = _consume_lots(wallet, actual - held.credits, now=now)
        HoldAllocation.objects.bulk_create(
            [
                HoldAllocation(hold=held, lot=lot, credits=amount)
                for lot, amount in extra_taken
            ]
        )
    elif actual < held.credits:
        _refund_allocations(held, held.credits - actual)
        # A refund can resurrect a lot whose deadline passed while the work
        # ran; the sweep turns it straight back into an EXPIRATION row.
        _expire_due_lots(wallet, now=now)
    balance = _sync_balance(wallet, now=now)
    billed = list(held.allocations.select_related("lot").order_by("created_at", "id"))
    charged = [(alloc.lot, alloc.credits) for alloc in billed if alloc.credits > 0]
    txn_metadata = dict(held.metadata or {})
    txn_metadata.update(metadata or {})
    txn_metadata["hold_id"] = str(held.id)
    txn_metadata["lots"] = _consumption_metadata(charged)
    txn = Transaction.objects.create(
        wallet=wallet,
        lot=_single_lot(charged),
        type=held.type,
        amount_cents=None,
        credits_delta=-actual,
        balance_after=balance,
        description=description or held.description,
        metadata=txn_metadata,
    )
    _settle(held, HoldStatus.CAPTURED, now=now)
    return txn


def _meter_only_capture(
    held: CreditHold, wallet, *, actual: int, description, metadata, now
) -> Transaction:
    """Bill a waived hold at zero and settle it. See :mod:`stapel_billing.internal`."""
    balance = _sync_balance(wallet, now=now)
    txn_metadata = dict(held.metadata or {})
    txn_metadata.update(metadata or {})
    txn_metadata["hold_id"] = str(held.id)
    txn_metadata["lots"] = []
    # The hold's own waived figure was an estimate; the capture knows the
    # real one, and the real one is what a usage report wants.
    txn_metadata = internal.mark(txn_metadata, credits=actual)
    txn = Transaction.objects.create(
        wallet=wallet,
        lot=None,
        type=held.type,
        amount_cents=None,
        credits_delta=0,
        balance_after=balance,
        description=description or held.description,
        metadata=txn_metadata,
    )
    _settle(held, HoldStatus.CAPTURED, now=now)
    logger.info(
        "capture waived for internal wallet %s: hold %s metered at zero cost "
        "(%s credit(s), txn %s)",
        wallet.id,
        held.id,
        actual,
        txn.id,
    )
    return txn


@transaction.atomic
def release(*, hold_id, expired: bool = False) -> CreditHold:
    """Give a hold's credits back, with the expiry they were taken with.

    Idempotent: releasing a hold that is already captured, released or
    expired is a no-op returning the hold as it stands — a retried release
    must not conjure credits.

    *expired* only changes the recorded outcome (``expired`` instead of
    ``released``); it is what the crash-safety sweep passes so that "the
    caller gave the credits back" and "nobody ever came back for them" stay
    distinguishable.
    """
    now = timezone.now()
    held, wallet = _load_hold_for_update(hold_id)
    if held.status != HoldStatus.HELD:
        logger.info("release is a no-op: hold %s is %s", held.id, held.status)
        return held
    _expire_due_lots(wallet, now=now)
    outstanding = sum(alloc.credits for alloc in held.allocations.all())
    _refund_allocations(held, outstanding)
    # Same reason as in capture(): credits can come back into a lot whose
    # deadline has already passed, and they must die rather than be renewed.
    _expire_due_lots(wallet, now=now)
    _sync_balance(wallet, now=now)
    _settle(held, HoldStatus.EXPIRED if expired else HoldStatus.RELEASED, now=now)
    return held


# ─── Account merge ──────────────────────────────────────────
#
# A merge is the opposite of an erasure: nothing goes away, the rows change
# owner. It lives here rather than in ``actions.py`` for the same reason
# ``erase_subject`` lives in ``gdpr.py`` — a balance is written only through
# this module, and a handler that moved credits on its own would be a second
# implementation of the wallet's invariants, free to drift from this one.


def merge_idempotency_key(from_user_id, into_user_id) -> str:
    """The deterministic ledger key for one merge of one pair of accounts.

    Derived from the pair rather than minted, so a redelivery of an
    at-least-once event computes the SAME key, finds the row the first
    delivery wrote and credits nothing — the one guard that makes the
    transfer provably once. Same idea as the erasure receipt id in
    :mod:`stapel_billing.actions`.

    Digested rather than concatenated because the value is stored: a
    readable ``merge:<from>:<into>`` would make ``idempotency_key`` a second
    copy of two account ids in a column erasure does not scrub, next to a
    ``user_id`` this package goes to some trouble to pseudonymize.
    """
    import hashlib

    digest = hashlib.sha256(
        f"{from_user_id}:{into_user_id}".encode()
    ).hexdigest()[:32]
    return f"merge:{digest}"


@transaction.atomic
def merge_wallets(*, from_user_id, into_user_id) -> dict[str, int]:
    """Fold one account's wallet into another's — the credit half of a merge.

    Auth's ``user.merged`` says ``from_user_id`` ceased to exist and every
    row that named it belongs to ``into_user_id`` now. Here that means:

    * the merged wallet's **lots move**, and with them the balance. Lots are
      moved rather than summed into a number because a lot is where the
      credits came from and when they die — a subscription bundle that was
      about to expire must not become non-expiring cash by changing owner,
      which is exactly what adding two integers would do;
    * transactions, holds and debts move with them, so the survivor's ledger
      explains the survivor's balance without a gap;
    * the survivor gets one **explicit ledger row** for the change
      (``TransactionType.ADJUSTMENT``). The balance is never written
      silently: a wallet that gained credits with no row saying why is a
      support answer nobody can give;
    * the merged wallet is closed at zero and stamped ``merged_into``, so a
      redelivery cannot find it and credit a second time.

    Returns the counts of what moved, so a redelivery's zeroes are visible
    rather than assumed. An account this module holds no wallet for is not
    an error: it moves nothing and says so.

    The survivor's wallet is created if it does not exist. That is a foreign
    key to a user this service must already know about — ``into_user_id`` is
    announced by its own projection event ahead of the merge — and if it
    does not yet, the resulting ``IntegrityError`` is deliberately NOT
    caught: the event is not poison, it is early, and redelivery is what
    at-least-once delivery is for.
    """
    counts = {
        "wallets": 0,
        "credits": 0,
        "credit_lots": 0,
        "transactions": 0,
        "credit_holds": 0,
        "credit_debts": 0,
        "subscriptions": 0,
        "forfeited": 0,
    }
    key = merge_idempotency_key(from_user_id, into_user_id)
    if Transaction.objects.filter(idempotency_key=key).exists():
        # This merge already wrote its ledger row. Nothing below may run
        # again — the credit is the part that must happen exactly once.
        logger.info("wallet merge %s already applied — nothing to do", key)
        return counts

    # Lock order (MODULE.md): the subscription rows before any wallet. A
    # webhook for either user takes its subscription and then its wallet.
    from . import account_links

    account_links.lock_accounts((from_user_id, into_user_id), exclusive=False)
    _lock_subscriptions_of(from_user_id, into_user_id)
    detached = _merge_subscription(from_user_id, into_user_id)
    counts["subscriptions"] = 1 if detached else 0

    # The survivor's erasure has to find what stays outside its own rows.
    account_links.remember_merge(
        from_user_id, into_user_id,
        detached=detached if detached and detached.user_id is None else None,
    )
    CancellationSurvey.objects.filter(user_id=from_user_id).update(user_id=into_user_id)

    merged = Wallet.objects.filter(user_id=from_user_id).first()
    if merged is None:
        return counts

    survivor, _ = Wallet.objects.get_or_create(
        user_id=into_user_id, defaults={"currency": merged.currency}
    )
    # Locked in primary-key order, not in "merged then survivor" order: two
    # guests merging into one account concurrently would otherwise take the
    # same two rows in opposite orders and deadlock.
    locked = {
        w.pk: w
        for w in Wallet.objects.select_for_update()
        .filter(pk__in=[merged.pk, survivor.pk])
        .order_by("pk")
    }
    merged = locked[merged.pk]
    survivor = locked[survivor.pk]

    now = timezone.now()
    # Before counting: credits that died of old age must not travel as live
    # ones, and the EXPIRATION rows belong on the wallet that held them.
    _expire_due_lots(merged, now=now)
    counts["forfeited"] = _forfeit_lots_on_merge(merged, now=now)
    moved_credits = _live_balance(merged, now=now)

    # A hold's idempotency key is unique per wallet, so two accounts that
    # happened to receive the same caller key cannot land on one wallet.
    # Vanishingly rare, and an IntegrityError here would be a poison
    # message: rename the arriving row instead of failing the merge.
    taken = set(
        CreditHold.objects.filter(wallet=survivor).values_list(
            "idempotency_key", flat=True
        )
    )
    if taken:
        for clash in CreditHold.objects.filter(
            wallet=merged, idempotency_key__in=taken
        ):
            clash.idempotency_key = f"{clash.idempotency_key}:merged:{merged.pk}"
            clash.save(update_fields=["idempotency_key"])

    counts["credit_lots"] = CreditLot.objects.filter(wallet=merged).update(
        wallet=survivor
    )
    counts["transactions"] = Transaction.objects.filter(wallet=merged).update(
        wallet=survivor
    )
    counts["credit_holds"] = CreditHold.objects.filter(wallet=merged).update(
        wallet=survivor
    )
    counts["credit_debts"] = CreditDebt.objects.filter(wallet=merged).update(
        wallet=survivor
    )

    merged.balance = 0
    merged.user = None
    merged.merged_into = survivor
    merged.save(update_fields=["balance", "user", "merged_into", "updated_at"])
    counts["wallets"] = 1
    counts["credits"] = moved_credits

    # Derived from the lots that just arrived, not incremented — the same
    # rule every other operation here follows. Expiry first, as everywhere
    # else: a ``balance_after`` counting credits the customer can no longer
    # spend is a ledger row that lies.
    _expire_due_lots(survivor, now=now)
    balance = _sync_balance(survivor, now=now)
    Transaction.objects.create(
        wallet=survivor,
        type=TransactionType.ADJUSTMENT,
        credits_delta=moved_credits,
        balance_after=balance,
        description="Credits merged from a folded account",
        metadata={"merge": True, "merged_wallet_id": str(merged.pk),
                  "idempotency_key": key},
        idempotency_key=key,
    )
    # After the merge row, so the ledger reads in the order it happened: the
    # credits arrived, then any debt the survivor carries took its share.
    _settle_debts(survivor, now=now)
    return counts


def _forfeit_lots_on_merge(wallet, *, now) -> int:
    """Expire the merged wallet's account-bound credits. Returns credits forfeited.

    Lots whose source is in ``MERGE_FORFEIT_LOT_SOURCES`` — and the
    ``hold_release`` lots that carry credits back to them — belong to the
    account they were given to. Moving them on a merge turns every throwaway
    account into a transferable grant. Each forfeited lot gets an EXPIRATION
    row on the wallet that held it, so the ledger says where they went.
    """
    from .conf import merge_forfeit_lot_sources

    sources = merge_forfeit_lot_sources()
    if not sources:
        return 0
    grant_txn_ids = set(
        CreditLot.objects.filter(wallet=wallet, source__in=sources)
        .exclude(granting_transaction_id__isnull=True)
        .values_list("granting_transaction_id", flat=True)
    )
    condition = Q(source__in=sources)
    if grant_txn_ids:
        condition |= Q(
            source=LotSource.HOLD_RELEASE, granting_transaction_id__in=grant_txn_ids
        )
    lots = list(
        CreditLot.objects.select_for_update()
        .filter(condition, wallet=wallet, credits_remaining__gt=0)
        .order_by("created_at", "id")
    )
    if not lots:
        return 0
    running = _live_balance(wallet, now=now)
    total = 0
    for lot in lots:
        amount = lot.credits_remaining
        lot.credits_remaining = 0
        lot.save(update_fields=["credits_remaining"])
        running -= amount
        total += amount
        Transaction.objects.create(
            wallet=wallet,
            lot=lot,
            type=TransactionType.EXPIRATION,
            amount_cents=None,
            credits_delta=-amount,
            balance_after=running,
            description="Credits not transferable on account merge",
            metadata={
                "lot_id": str(lot.id),
                "source": lot.source,
                "merge_forfeit": True,
            },
        )
    _sync_balance(wallet, now=now)
    logger.info(
        "merge: forfeited %s account-bound credit(s) in %s lot(s) on wallet %s",
        total,
        len(lots),
        wallet.id,
    )
    return total


def _lock_subscriptions_of(*user_ids) -> None:
    """Lock the existing subscription rows of *user_ids*, in primary-key order.

    ``no_key``: a plain ``FOR UPDATE`` would also block foreign-key inserts
    that reference the row (``CompPeriod``).
    """
    list(
        Subscription.objects.select_for_update(no_key=True)
        .filter(user_id__in=user_ids)
        .order_by("pk")
        .values_list("pk", flat=True)
    )


def _merge_subscription(from_user_id, into_user_id) -> Optional[Subscription]:
    """Move or detach the merged account's subscription. Returns the row, if any.

    ``Subscription`` is one per user, so the survivor's plan wins whenever
    it has one: the merged row is detached rather than cancelled, because
    cancelling reaches into Stripe and a merge is not a decision about
    anybody's billing. When the survivor has NO subscription the row moves
    to it whole — a plan someone is paying for must not evaporate because
    they signed in.
    """
    merged = Subscription.objects.filter(user_id=from_user_id).first()
    if merged is None:
        return None
    if Subscription.objects.filter(user_id=into_user_id).exists():
        merged.user = None
    else:
        merged.user_id = into_user_id
    merged.save(update_fields=["user", "updated_at"])
    return merged


# ─── Plan bundles granted without a payment provider ────────
#
# Every credit this module granted before 0.11.0 came out of a Stripe
# webhook. A plan whose bundle is not sold through Stripe — the free tier,
# an invoiced enterprise agreement, a plan a host assigns from its own
# admin — therefore never granted anything at all: its
# ``monthly_credits_included`` was a number in a catalogue that no code
# path read. The grant below is that missing path.


#: How the default period key is spelled. Monthly, because
#: ``monthly_credits_included`` is monthly; a host on another cadence
#: passes its own *period_key* and *expires_at*.
_PERIOD_KEY_FORMAT = "%Y-%m"


def current_period_key(now=None) -> str:
    """The key identifying the current bundle period (``"2026-08"``).

    The period key is the idempotency unit: one bundle per (wallet, plan,
    period), whatever the sweep's cadence or how many times it runs.
    """
    return (now or timezone.now()).strftime(_PERIOD_KEY_FORMAT)


def _month_bounds(period_key: str):
    """(start, end) of a ``YYYY-MM`` key, or (None, None) if it is not one.

    A host with weekly or contract-shaped periods passes its own key and
    its own ``expires_at``; guessing an end for a key we cannot parse would
    be a fabricated deadline on real credits.
    """
    from datetime import datetime, timezone as _tz

    try:
        start = datetime.strptime(period_key, _PERIOD_KEY_FORMAT).replace(tzinfo=_tz.utc)
    except (TypeError, ValueError):
        return None, None
    end = (
        start.replace(year=start.year + 1, month=1)
        if start.month == 12
        else start.replace(month=start.month + 1)
    )
    return start, end


@transaction.atomic
def grant_plan_bundle(
    *,
    user=None,
    user_id=None,
    wallet=None,
    plan_slug: str,
    period_key: Optional[str] = None,
    credits: Optional[int] = None,
    expires_at=None,
    type: str = TransactionType.SUBSCRIPTION_BONUS,
    source: str = LotSource.SUBSCRIPTION,
    description: Optional[str] = None,
    metadata: Optional[dict] = None,
) -> Optional[Transaction]:
    """Grant one period's plan bundle to a wallet, without a payment provider.

    Idempotent per ``(wallet, plan, period)`` — two sweeps in one month,
    an operator re-running the job by hand and a host that also grants at
    signup all produce one bundle. The claim goes through the same unique
    row as the Stripe grants (``ProviderGrant``, ``provider="local"``), so
    the deduplication is a database constraint rather than a read-then-write
    guard two workers can both pass.

    The lot EXPIRES: a bundle that belongs to a period must die with it, or
    a free tier quietly becomes a growing balance nobody sold. *expires_at*
    defaults to the end of the ``YYYY-MM`` period the key names.

    Returns the grant's :class:`~stapel_billing.models.Transaction`, or
    ``None`` when there was nothing to grant — the plan bundles no credits,
    the period is already granted, or the period is in the past.
    """
    entry = get_plan(plan_slug)
    if credits is None:
        if entry is None:
            logger.error(
                "grant_plan_bundle: plan %r is not in STAPEL_BILLING['PLANS'] "
                "and no explicit credits were given — nothing granted",
                plan_slug,
            )
            return None
        credits = entry.monthly_credits_included
    if not credits or credits <= 0:
        return None
    if user is None:
        if user_id is None and wallet is not None:
            user_id = wallet.user_id
        if user_id is None:
            raise ValueError("grant_plan_bundle needs user, user_id or wallet")
        user = _get_user_model().objects.filter(pk=user_id).first()
        if user is None:
            logger.warning("grant_plan_bundle: no user %s", user_id)
            return None
    period_key = period_key or current_period_key()
    if expires_at is None:
        _, expires_at = _month_bounds(period_key)
        if expires_at is None:
            logger.error(
                "grant_plan_bundle: period_key %r is not YYYY-MM and no "
                "expires_at was given — refusing to grant credits with a "
                "deadline nobody set",
                period_key,
            )
            return None
    if expires_at <= timezone.now():
        logger.info(
            "grant_plan_bundle: period %s of plan %s is already over — "
            "nothing granted",
            period_key,
            plan_slug,
        )
        return None
    if wallet is None:
        wallet = get_or_create_wallet(user)
    # The claim is per WALLET, not per user: the wallet is what the credits
    # land in, and it is the identity that survives the owner's erasure.
    if not claim_provider_object(
        scope=ProviderGrant.SCOPE_PLAN_BUNDLE,
        external_id=f"{wallet.id}:{plan_slug}:{period_key}",
        provider="local",
    ):
        return None
    return credit(
        user=user,
        credits=credits,
        type=type,
        source=source,
        expires_at=expires_at,
        description=description or f"Plan bundle: {plan_slug} ({period_key})",
        metadata={
            **(metadata or {}),
            "plan": plan_slug,
            "period_key": period_key,
            "grant": "plan_bundle",
        },
        idempotency_key=f"plan-bundle:{plan_slug}:{period_key}",
    )


#: Statuses under which a local Subscription row speaks for its plan —
#: the same grace window the entitlement check uses.
_GRANTING_SUBSCRIPTION_STATUSES = frozenset(
    {
        SubscriptionStatus.ACTIVE,
        SubscriptionStatus.TRIALING,
        SubscriptionStatus.PAST_DUE,
    }
)

#: How many wallets the default resolver holds in memory at a time.
_ENTITLEMENT_CHUNK = 500


def default_plan_bundle_entitlements() -> Iterable[dict]:
    """Who gets a non-provider plan bundle — the default the seam falls back to.

    Walks the wallets this deployment already has and yields the ones whose
    effective plan bundles credits that nothing else grants:

    * a wallet whose owner has a live ``Subscription`` row → that row's
      plan, UNLESS the row carries a ``stripe_subscription_id``, in which
      case the provider's invoices grant the bundle and granting again here
      would double it;
    * every other wallet → the ``Subscription.plan`` field default (the
      free tier on a stock deployment), which is exactly the population
      whose ``monthly_credits_included`` was dead code.

    Wallets only: a user with no wallet row has never touched billing, and
    walking the whole user table is not something a library gets to decide
    for a host. A host that wants users pre-granted at signup calls
    :func:`grant_plan_bundle` there, or replaces this resolver through
    ``STAPEL_BILLING["PLAN_BUNDLE_ENTITLEMENTS"]`` — plan membership is
    host knowledge, and this default is a guess that happens to be right
    for hosts that keep the plan on the local Subscription row.
    """
    from itertools import islice

    default_slug = Subscription._meta.get_field("plan").get_default()
    rows = (
        Wallet.objects.exclude(user=None)
        .order_by("created_at", "id")
        .values_list("id", "user_id")
        .iterator(chunk_size=_ENTITLEMENT_CHUNK)
    )
    while True:
        chunk = list(islice(rows, _ENTITLEMENT_CHUNK))
        if not chunk:
            return
        subs = {
            sub.user_id: sub
            for sub in Subscription.objects.filter(
                user_id__in=[user_id for _, user_id in chunk]
            ).only("user_id", "plan", "status", "stripe_subscription_id")
        }
        for wallet_id, user_id in chunk:
            sub = subs.get(user_id)
            if sub is not None and sub.status in _GRANTING_SUBSCRIPTION_STATUSES:
                if sub.stripe_subscription_id:
                    continue  # the provider's invoices already grant this one
                slug = sub.plan
            else:
                slug = default_slug
            entry = get_plan(slug)
            if entry is None or entry.monthly_credits_included <= 0:
                continue
            yield {"wallet_id": wallet_id, "user_id": user_id, "plan": slug}


def plan_bundle_entitlements() -> Iterable[dict]:
    """The configured "who is entitled" resolver, normalised.

    The seam is ``STAPEL_BILLING["PLAN_BUNDLE_ENTITLEMENTS"]`` (a dotted
    path, resolved through import_strings). It yields either mappings —
    ``{"user_id": ..., "plan": ..., optionally "wallet_id", "credits",
    "period_key", "expires_at"}`` — or ``(user_id, plan_slug)`` pairs.
    Anything else is skipped with a log line rather than crashing the
    sweep: one malformed row must not stop the month's grants.
    """
    from .conf import billing_settings

    resolver = billing_settings.PLAN_BUNDLE_ENTITLEMENTS
    if not callable(resolver):
        logger.error(
            "STAPEL_BILLING['PLAN_BUNDLE_ENTITLEMENTS'] is %r, which is not "
            "callable — no plan bundles will be granted",
            resolver,
        )
        return
    for row in resolver():
        if isinstance(row, dict):
            if row.get("user_id") is None and row.get("wallet_id") is None:
                logger.error("plan bundle entitlement without a subject: %r", row)
                continue
            if not row.get("plan"):
                logger.error("plan bundle entitlement without a plan: %r", row)
                continue
            yield dict(row)
            continue
        try:
            user_id, plan_slug = row
        except (TypeError, ValueError):
            logger.error("unusable plan bundle entitlement row: %r", row)
            continue
        yield {"user_id": user_id, "plan": plan_slug}


def reconcile_wallet_balances() -> list[dict]:
    """Report wallets whose cached balance disagrees with their lots.

    The cache is maintained under the wallet's row lock by every operation
    here, so a disagreement means something wrote a balance outside this
    module or the expiry worker is not running. Reported, never
    silently corrected: a cache quietly rewritten to match hides both.
    """
    now = timezone.now()
    drifted = (
        Wallet.objects.annotate(
            lot_total=Coalesce(
                Sum("lots__credits_remaining", filter=_live_lot_filter_for_join(now)),
                Value(0),
            )
        )
        .exclude(lot_total=F("balance"))
        .values("id", "balance", "lot_total")
    )
    report = []
    for row in drifted:
        logger.error(
            "wallet %s balance cache says %s, its live lots sum to %s — "
            "something wrote the balance outside stapel_billing.services, or "
            "expire_credit_lots is not scheduled (see stapel_billing.W105)",
            row["id"],
            row["balance"],
            row["lot_total"],
        )
        report.append(
            {
                "wallet_id": str(row["id"]),
                "cached_balance": row["balance"],
                "lot_balance": row["lot_total"],
            }
        )
    return report


def _live_lot_filter_for_join(now) -> Q:
    """:func:`_live_lot_filter` spelled across the ``lots`` reverse relation."""
    return Q(lots__credits_remaining__gt=0) & (
        Q(lots__expires_at__isnull=True) | Q(lots__expires_at__gt=now)
    )


# ─── Payment provider ───────────────────────────────────────


def get_provider() -> PaymentProvider:
    """Instantiate the configured PaymentProvider (Stripe by default).

    Raises :class:`~stapel_billing.providers.base.CreditPurchasesDisabled`
    when the host declared ``PAYMENT_PROVIDER = None`` (no credit sales).
    """
    from .conf import billing_settings
    from .providers.base import CreditPurchasesDisabled

    cls = billing_settings.PAYMENT_PROVIDER
    if cls is None:
        raise CreditPurchasesDisabled(
            "STAPEL_BILLING['PAYMENT_PROVIDER'] is None: this deployment sells no credits"
        )
    if not (isinstance(cls, type) and issubclass(cls, PaymentProvider)):
        raise TypeError(
            "STAPEL_BILLING['PAYMENT_PROVIDER'] must point to a "
            f"PaymentProvider subclass, got {cls!r}"
        )
    return cls()


def create_checkout_session(
    *, user, package: Optional[str], plan: Optional[str], success_url: str, cancel_url: str
):
    """Create a checkout session for either a one-off package or a plan.

    Returns a (checkout_url, session_id) tuple. A package goes straight to
    the configured payment provider. A plan goes through the plan checkout
    (MODULE.md, "Plan checkout"): it raises :class:`PlanCheckoutRefused`
    when the caller's subscription will renew, or while another request of
    theirs is creating a session; otherwise the caller's older open session
    is expired and one new session is created and recorded.

    Call it outside a database transaction. Inside one it still works and
    logs a WARNING: the provider is then asked inside that transaction.
    """
    if package or not plan:
        url, session_id = get_provider().create_checkout_session(
            user=user,
            package=package,
            plan=plan,
            success_url=success_url,
            cancel_url=cancel_url,
        )
        if package:
            _record_package_session(user, session_id)
        return url, session_id
    return _create_plan_checkout_session(
        user=user, plan=plan, success_url=success_url, cancel_url=cancel_url
    )


# ─── Plan checkout: refusal, lease, open sessions ───────────

#: ``params.reason`` of a refused plan checkout.
PLAN_REFUSED_SUBSCRIPTION_ACTIVE = "subscription_active"
PLAN_REFUSED_PAYMENT_PAST_DUE = "payment_past_due"
PLAN_REFUSED_CHECKOUT_IN_PROGRESS = "checkout_in_progress"

#: ``params.resolution``: what a client offers instead.
PLAN_RESOLUTION_NONE = "none"
PLAN_RESOLUTION_MANAGE_PAYMENT = "manage_payment"
PLAN_RESOLUTION_CANCEL_FIRST = "cancel_first"
PLAN_RESOLUTION_RETRY = "retry"

#: ``Retry-After`` of a ``checkout_in_progress`` refusal that no lease age
#: can bound (a session being paid, a lost lock wait).
PLAN_CHECKOUT_RETRY_AFTER_SECONDS = 5

#: The provider's default session lifetime (24 hours at Stripe), and the
#: bounds a configured ``CHECKOUT_SESSION_TTL_SECONDS`` is held to.
DEFAULT_CHECKOUT_SESSION_LIFETIME_SECONDS = 24 * 3600
MIN_CHECKOUT_SESSION_TTL_SECONDS = 1800

#: A session row is dropped without asking the provider only this long
#: after the session's lifetime ended, so a provider whose clock or
#: lifetime runs a little longer has expired it by then.
CHECKOUT_SESSION_ROW_GRACE_SECONDS = 600

#: Statuses the local row is trusted in without asking the provider, while
#: its period end is in the future.
_TRUSTED_RENEWING_STATUSES = frozenset(
    {SubscriptionStatus.ACTIVE, SubscriptionStatus.TRIALING}
)

_PROCEED, _REFUSE, _MEASURE = "proceed", "refuse", "measure"


class PlanCheckoutRefused(Exception):
    """A plan checkout refused before or instead of a provider session.

    ``params`` is the ``409 error.409.plan_not_purchasable`` body's
    ``params``: ``reason``, ``plan``, ``status``, ``current_period_end``,
    ``resolution``. ``retry_after`` (seconds) is set for
    ``checkout_in_progress``.
    """

    def __init__(self, params: dict, retry_after: Optional[int] = None):
        super().__init__(params["reason"])
        self.params = params
        self.retry_after = retry_after


def _plan_refusal(reason, *, plan, sub, resolution, status=None, retry_after=None):
    paid = sub is not None and sub.is_paid
    if status is None and paid:
        status = sub.status
    period_end = sub.current_period_end if paid else None
    return PlanCheckoutRefused(
        {
            "reason": reason,
            "plan": plan,
            "status": status,
            "current_period_end": period_end.isoformat() if period_end else None,
            "resolution": resolution,
        },
        retry_after=retry_after,
    )


def _in_progress(plan, sub=None, retry_after=PLAN_CHECKOUT_RETRY_AFTER_SECONDS):
    return _plan_refusal(
        PLAN_REFUSED_CHECKOUT_IN_PROGRESS, plan=plan, sub=sub,
        resolution=PLAN_RESOLUTION_RETRY, retry_after=retry_after,
    )


def _plan_checkout_verdict(sub, now) -> str:
    """What the local row alone says about a new plan checkout.

    ``refuse``: a live paid subscription that will renew, in a status the
    row is trusted in (``active``, ``trialing``) and a period end still
    ahead. ``measure``: live, paid, not set to end, any other status or
    period. ``proceed``: no paid subscription, an ended one, or one set to
    end at its period end (it will not charge again).
    """
    if sub is None or not sub.is_paid or sub.status in _DEAD_STATUSES:
        return _PROCEED
    if sub.cancel_at_period_end:
        return _PROCEED
    if (
        sub.status in _TRUSTED_RENEWING_STATUSES
        and sub.current_period_end is not None
        and sub.current_period_end > now
    ):
        return _REFUSE
    return _MEASURE


def _refuse_renewing(plan, sub, measured_status=None):
    status = measured_status or sub.status
    if status in _TRUSTED_RENEWING_STATUSES:
        return _plan_refusal(
            PLAN_REFUSED_SUBSCRIPTION_ACTIVE, plan=plan, sub=sub,
            resolution=PLAN_RESOLUTION_NONE, status=status,
        )
    return _plan_refusal(
        PLAN_REFUSED_PAYMENT_PAST_DUE, plan=plan, sub=sub, status=status,
        resolution=(
            PLAN_RESOLUTION_MANAGE_PAYMENT if sub.stripe_customer_id
            else PLAN_RESOLUTION_CANCEL_FIRST
        ),
    )


def _plan_checkout_measure(user, plan) -> None:
    """Phase 0, no transaction: refuse on a state that can be trusted.

    A row in a status the verdict does not trust is measured at the
    provider first. Only a measurement of a renewing subscription refuses;
    ``missing``, ``unavailable`` and every other outcome proceed: what was
    not measured never refuses a customer. Nothing is written.
    """
    sub = Subscription.objects.filter(user=user).first()
    verdict = _plan_checkout_verdict(sub, timezone.now())
    if verdict == _REFUSE:
        raise _refuse_renewing(plan, sub)
    if verdict != _MEASURE:
        return
    measured = measure_subscription(sub.stripe_subscription_id)
    if measured.outcome == MEASURED:
        raw = (measured.subscription or {}).get("status")
        if measured.status is None:
            logger.error(
                "plan checkout for user %s: subscription %s has status %r, which "
                "this library does not know; it counts as live (a renewing one "
                "refuses as payment_past_due). "
                "stapel_billing.services._STRIPE_STATUS_MAP needs an entry.",
                user.pk, measured.subscription_id, raw,
            )
        if measured.is_renewing:
            raise _refuse_renewing(plan, sub, measured.status or raw)
        return
    if measured.outcome == MISSING:
        logger.warning(
            "plan checkout for user %s: subscription %s on their row is missing "
            "at the provider; the checkout proceeds and the row is left as it is",
            user.pk, measured.subscription_id,
        )
        return
    logger.info(
        "plan checkout for user %s: subscription %s not measured (%s: %s); "
        "the checkout proceeds",
        user.pk, measured.subscription_id, measured.outcome, measured.error,
    )


def _setting_seconds(key: str, default: Optional[int]) -> Optional[int]:
    from .conf import billing_settings

    value = getattr(billing_settings, key)
    if value in (None, ""):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        logger.error("STAPEL_BILLING[%r] = %r is not a number of seconds; using %r",
                     key, value, default)
        return default


def _plan_checkout_lease_seconds() -> int:
    from .conf import DEFAULTS

    default = DEFAULTS["CHECKOUT_LEASE_SECONDS"]
    return max(1, _setting_seconds("CHECKOUT_LEASE_SECONDS", default))


def _plan_checkout_session_ttl() -> Optional[int]:
    """The configured session lifetime, held to 1800..86400; None: the provider's."""
    ttl = _setting_seconds("CHECKOUT_SESSION_TTL_SECONDS", None)
    if ttl is None:
        return None
    return min(max(ttl, MIN_CHECKOUT_SESSION_TTL_SECONDS),
               DEFAULT_CHECKOUT_SESSION_LIFETIME_SECONDS)


def _plan_checkout_row_lifetime() -> timedelta:
    """How long a session row is kept before it is dropped without a call."""
    ttl = _plan_checkout_session_ttl() or DEFAULT_CHECKOUT_SESSION_LIFETIME_SECONDS
    return timedelta(seconds=ttl + CHECKOUT_SESSION_ROW_GRACE_SECONDS)


def _package_session_row_lifetime() -> timedelta:
    return timedelta(
        seconds=DEFAULT_CHECKOUT_SESSION_LIFETIME_SECONDS + CHECKOUT_SESSION_ROW_GRACE_SECONDS
    )


def _plan_checkout_session_rows(user_id):
    return ProviderGrant.objects.filter(
        provider=ProviderGrant.PROVIDER_LOCAL,
        scope=ProviderGrant.SCOPE_PLAN_CHECKOUT_SESSION,
        external_id__startswith=f"{user_id}:",
    )


def _checkout_session_rows(user_id):
    """The open sessions of a user on record, of plans and of packages."""
    return ProviderGrant.objects.filter(
        provider=ProviderGrant.PROVIDER_LOCAL,
        scope__in=(ProviderGrant.SCOPE_PLAN_CHECKOUT_SESSION,
                   ProviderGrant.SCOPE_PACKAGE_CHECKOUT_SESSION),
        external_id__startswith=f"{user_id}:",
    )


def _record_package_session(user, session_id) -> None:
    """Remember a package session for an erasure. Never raises: it can be paid."""
    external_id = f"{user.pk}:{session_id}"
    width = ProviderGrant._meta.get_field("external_id").max_length
    try:
        if not session_id or len(external_id) > width:
            raise ValueError("no usable session id")
        with transaction.atomic():
            ProviderGrant.objects.get_or_create(
                provider=ProviderGrant.PROVIDER_LOCAL,
                scope=ProviderGrant.SCOPE_PACKAGE_CHECKOUT_SESSION,
                external_id=external_id,
            )
    except Exception:  # noqa: BLE001 — the customer keeps the session
        logger.exception(
            "a package checkout session was not recorded: an erasure within its "
            "lifetime cannot expire it"
        )


def _plan_checkout_leases():
    return ProviderGrant.objects.filter(
        provider=ProviderGrant.PROVIDER_LOCAL, scope=ProviderGrant.SCOPE_PLAN_CHECKOUT
    )


def _lock_plan_checkout_row(user):
    """The buyer's subscription row, locked; a lock wait is bounded."""
    from .payments import _short_lock_wait

    with transaction.atomic(), _short_lock_wait():
        return (
            Subscription.objects.select_for_update(no_key=True).filter(user=user).first()
        )


def _insert_plan_checkout_lease(user, plan, sub, now):
    """INSERT the user's lease; a live holder refuses, a stale one is collected."""
    leases = _plan_checkout_leases().filter(external_id=str(user.pk))
    try:
        with transaction.atomic():
            return ProviderGrant.objects.create(
                provider=ProviderGrant.PROVIDER_LOCAL,
                scope=ProviderGrant.SCOPE_PLAN_CHECKOUT,
                external_id=str(user.pk),
            ).pk
    except IntegrityError:
        holder = leases.values_list("pk", "created_at").first()
    if holder is not None:
        held_for = now - holder[1]
        lease = timedelta(seconds=_plan_checkout_lease_seconds())
        if held_for < lease:
            left = int((lease - held_for).total_seconds()) + 1
            raise _in_progress(plan, sub, retry_after=max(1, left))
        logger.warning(
            "plan checkout for user %s: collecting a lease held for %s (a request "
            "that did not finish)", user.pk, held_for,
        )
        leases.filter(pk=holder[0]).delete()
    with transaction.atomic():
        return ProviderGrant.objects.create(
            provider=ProviderGrant.PROVIDER_LOCAL,
            scope=ProviderGrant.SCOPE_PLAN_CHECKOUT,
            external_id=str(user.pk),
        ).pk


def _plan_checkout_take_lease(user, plan):
    """Phase 1, one transaction: refuse, take the lease, read open sessions.

    Returns ``(lease_id, [(row_id, session_id), ...])``. Session rows older
    than their lifetime are left to :func:`_drop_abandoned_plan_checkout_rows`.
    """
    now = timezone.now()
    with transaction.atomic():
        Subscription.objects.get_or_create(user=user)
        sub = _lock_plan_checkout_row(user)
        if _plan_checkout_verdict(sub, now) == _REFUSE:
            raise _refuse_renewing(plan, sub)
        lease_id = _insert_plan_checkout_lease(user, plan, sub, now)
        rows = _plan_checkout_session_rows(user.pk).filter(
            created_at__gt=now - _plan_checkout_row_lifetime()
        )
        open_sessions = [
            (pk, external_id.split(":", 1)[1])
            for pk, external_id in rows.order_by("created_at").values_list("pk", "external_id")
        ]
    return lease_id, open_sessions


def _plan_checkout_record_session(user, lease_id, expired_row_ids, session_id) -> bool:
    """Phase 3, one transaction: give back the lease, record the new session.

    False when the lease is no longer this request's (collected as stale)
    or the row became renewing meanwhile: the session must not be handed
    out. The rows of sessions whose expiry was confirmed are deleted either
    way.
    """
    now = timezone.now()
    with transaction.atomic():
        sub = _lock_plan_checkout_row(user)
        held, _ = _plan_checkout_leases().filter(pk=lease_id).delete()
        if expired_row_ids:
            _plan_checkout_session_rows(user.pk).filter(pk__in=expired_row_ids).delete()
        if not held or _plan_checkout_verdict(sub, now) == _REFUSE:
            return False
        external_id = f"{user.pk}:{session_id}"
        width = ProviderGrant._meta.get_field("external_id").max_length
        if width and len(external_id) > width:
            logger.error(
                "plan checkout session %s of user %s is too long for its record "
                "(%d > %d characters): not recorded, so the next checkout cannot "
                "expire it", session_id, user.pk, len(external_id), width,
            )
            return True
        try:
            with transaction.atomic():
                ProviderGrant.objects.create(
                    provider=ProviderGrant.PROVIDER_LOCAL,
                    scope=ProviderGrant.SCOPE_PLAN_CHECKOUT_SESSION,
                    external_id=external_id,
                )
        except IntegrityError:
            pass
    return True


def _release_plan_checkout_lease(user, lease_id, expired_row_ids) -> None:
    """Give back the lease of a request that creates no session. Never raises."""
    try:
        with transaction.atomic():
            _plan_checkout_leases().filter(pk=lease_id).delete()
            if expired_row_ids:
                _plan_checkout_session_rows(user.pk).filter(pk__in=expired_row_ids).delete()
    except Exception:  # noqa: BLE001 — the lease then ends by its age
        logger.exception("plan checkout for user %s: could not give back lease %s",
                         user.pk, lease_id)


def _plan_checkout_key(lease_id, plan, success_url, cancel_url) -> str:
    """The provider idempotency key: the stored lease id and the request."""
    import hashlib
    import json

    digest = hashlib.sha256(
        json.dumps([plan, success_url, cancel_url]).encode()
    ).hexdigest()[:16]
    return f"plan-checkout:{lease_id}:{digest}"


def _expire_plan_sessions(provider, open_sessions):
    """Phase 2: expire each recorded session. Returns (confirmed row ids, paid ids).

    A session the provider did not answer about stays recorded; the next
    request asks again. Never called inside a transaction of this module.
    """
    from .providers.base import (
        CHECKOUT_ALREADY_EXPIRED,
        CHECKOUT_EXPIRED,
        CHECKOUT_MISSING,
        CHECKOUT_PAID,
    )

    confirmed, paid = [], []
    for row_id, session_id in open_sessions:
        try:
            answer = provider.expire_checkout_session(session_id)
        except Exception as exc:  # noqa: BLE001 — unreachable, not paid
            logger.warning(
                "plan checkout session %s could not be expired (%s: %s); the new "
                "session is created anyway and the old one stays on record",
                session_id, type(exc).__name__, exc,
            )
            continue
        if answer in (CHECKOUT_EXPIRED, CHECKOUT_ALREADY_EXPIRED, CHECKOUT_MISSING):
            confirmed.append(row_id)
        elif answer == CHECKOUT_PAID:
            paid.append(session_id)
        else:
            logger.warning(
                "plan checkout session %s: the provider's expiry answered %r; kept "
                "on record", session_id, answer,
            )
    return confirmed, paid


def _expire_unreturned_session(provider, user, session_id) -> None:
    """Expire a session whose URL is not handed out. Never raises."""
    try:
        provider.expire_checkout_session(session_id)
    except Exception as exc:  # noqa: BLE001 — nobody holds its URL
        logger.warning(
            "plan checkout session %s of user %s was not handed out and could not "
            "be expired (%s: %s)", session_id, user.pk, type(exc).__name__, exc,
        )


def _plan_checkout_in_caller_transaction() -> bool:
    """A transaction of the caller is open on the connection of ``Subscription``.

    The blocks a test case opens around each test do not count.
    """
    from django.db import connections, router

    conn = connections[router.db_for_write(Subscription)]
    if any(not getattr(b, "_from_testcase", False) for b in conn.atomic_blocks):
        return True
    return not conn.in_atomic_block and not conn.get_autocommit()


def _create_plan_checkout_session(*, user, plan, success_url, cancel_url):
    from .payments import PaymentBusy, _with_lock_retry

    if _plan_checkout_in_caller_transaction():
        logger.warning(
            "services.create_checkout_session runs inside a database transaction: "
            "the payment provider is called inside it, and the checkout lease and "
            "the subscription row lock are held until that transaction ends, so "
            "a concurrent checkout of the same user waits on the row lock and is "
            "refused when the lock timeout passes. Call it outside a transaction "
            "(transaction.non_atomic_requests on the view); from 0.30.0 this raises."
        )
    provider = get_provider()
    _plan_checkout_measure(user, plan)
    try:
        lease_id, open_sessions = _with_lock_retry(
            "plan checkout", lambda: _plan_checkout_take_lease(user, plan)
        )
    except PaymentBusy:
        raise _in_progress(plan) from None

    confirmed, paid = _expire_plan_sessions(provider, open_sessions)
    if paid:
        _release_plan_checkout_lease(user, lease_id, confirmed)
        logger.warning(
            "plan checkout for user %s: session %s is being paid; no new session",
            user.pk, ", ".join(paid),
        )
        raise _in_progress(plan)
    kwargs = {"user": user, "package": None, "plan": plan,
              "success_url": success_url, "cancel_url": cancel_url}
    if getattr(provider, "checkout_session_options", False) is True:
        kwargs["idempotence_key"] = _plan_checkout_key(lease_id, plan, success_url, cancel_url)
        kwargs["expires_in_seconds"] = _plan_checkout_session_ttl()
    try:
        url, session_id = provider.create_checkout_session(**kwargs)
    except BaseException:
        _release_plan_checkout_lease(user, lease_id, confirmed)
        raise

    try:
        recorded = _with_lock_retry(
            "plan checkout",
            lambda: _plan_checkout_record_session(user, lease_id, confirmed, session_id),
        )
    except PaymentBusy:
        _release_plan_checkout_lease(user, lease_id, [])
        recorded = False
    except BaseException:
        _release_plan_checkout_lease(user, lease_id, [])
        _expire_unreturned_session(provider, user, session_id)
        raise
    if not recorded:
        _expire_unreturned_session(provider, user, session_id)
        raise _in_progress(plan)
    return url, session_id


def _forget_plan_checkout_session(event: dict) -> None:
    """A completed session is no longer open: delete its row, if any."""
    obj = (event.get("data") or {}).get("object") or {}
    metadata = obj.get("metadata") or {}
    user_id, session_id = metadata.get("user_id"), obj.get("id")
    if not (user_id and session_id):
        return
    _checkout_session_rows(user_id).filter(
        external_id=f"{user_id}:{session_id}"
    ).delete()


#: How long the row of a session is kept when the provider cannot say how it
#: ended.
UNREADABLE_SESSION_ROW_LIFETIME = timedelta(days=30)
_SESSION_READS_PER_RUN = 200


def _checkout_is_applied(session_id: str) -> bool:
    return ProviderGrant.objects.filter(
        scope=ProviderGrant.SCOPE_CHECKOUT_SESSION, external_id=session_id
    ).exists()


def _drop_abandoned_plan_checkout_rows() -> int:
    """Delete leases past the lease time and the rows of sessions that ended.

    A session row past its lifetime goes once the provider says the session
    has expired, or its payment is applied. One that is paid and not applied
    stays: its event is still to come, and an erasure has to know of it. A
    provider that cannot tell keeps the row for
    :data:`UNREADABLE_SESSION_ROW_LIFETIME`. Run hourly by
    ``tasks.settle_plan_checkouts``. Returns the number of rows deleted.
    """
    from .providers.base import CHECKOUT_COMPLETE, CHECKOUT_EXPIRED, CHECKOUT_MISSING

    now = timezone.now()
    local = ProviderGrant.objects.filter(provider=ProviderGrant.PROVIDER_LOCAL)
    dropped, _ = local.filter(
        scope=ProviderGrant.SCOPE_PLAN_CHECKOUT,
        created_at__lte=now - timedelta(seconds=_plan_checkout_lease_seconds()),
    ).delete()
    over = local.filter(
        Q(
            scope=ProviderGrant.SCOPE_PLAN_CHECKOUT_SESSION,
            created_at__lte=now - _plan_checkout_row_lifetime(),
        )
        | Q(
            scope=ProviderGrant.SCOPE_PACKAGE_CHECKOUT_SESSION,
            created_at__lte=now - _package_session_row_lifetime(),
        )
    )
    unread, unapplied, failed = [], 0, set()
    # In random order: rows that stay must not keep the others from being read.
    for row in over.order_by("?")[:_SESSION_READS_PER_RUN]:
        session_id = row.external_id.split(":", 1)[1]
        try:
            provider = get_provider()
            with provider.bounded_calls():
                state = provider.checkout_session_state(session_id)
        except NotImplementedError:
            state = CHECKOUT_MISSING
        except Exception as exc:  # noqa: BLE001 — asked again by the next run
            failed.add(type(exc).__name__)
            continue
        if state == CHECKOUT_EXPIRED or (
            state == CHECKOUT_COMPLETE and _checkout_is_applied(session_id)
        ):
            dropped += local.filter(pk=row.pk).delete()[0]
        elif state == CHECKOUT_MISSING:
            unread.append(row.pk)
        elif state == CHECKOUT_COMPLETE:
            unapplied += 1
    if unread:
        dropped += local.filter(
            pk__in=unread, created_at__lte=now - UNREADABLE_SESSION_ROW_LIFETIME
        ).delete()[0]
    if unapplied:
        logger.error(
            "%d paid checkout session(s) past their lifetime have no applied event: "
            "send their checkout.session.completed again from the provider", unapplied,
        )
    if failed:
        logger.warning("checkout sessions could not be read (%s)", ", ".join(sorted(failed)))
    return dropped


def create_customer_portal(*, customer_id: str, return_url: str) -> str:
    return get_provider().create_portal_session(
        customer_id=customer_id, return_url=return_url
    )


def cancel_provider_subscription(subscription_id: str) -> None:
    """Cancel the provider-side subscription. Raises on remote failure."""
    get_provider().cancel_subscription(subscription_id)


def verify_stripe_signature(payload: bytes, sig_header: str) -> dict:
    """Parse + verify a provider webhook payload.  Returns the event dict."""
    return get_provider().verify_webhook(payload, sig_header)


# ─── Milestones (comm actions + Django signals) ─────────────


def _epoch_to_datetime(ts):
    """Convert a Stripe unix timestamp to an aware UTC datetime, or None.

    Stripe encodes period boundaries as integer unix seconds. Anything that
    is not a real number (missing key, ``None``) yields ``None`` — the honest
    "unknown" rather than a fabricated epoch-zero timestamp.
    """
    if not isinstance(ts, (int, float)) or isinstance(ts, bool):
        return None
    from datetime import datetime, timezone as _tz

    return datetime.fromtimestamp(ts, tz=_tz.utc)


def _future_or_none(value):
    """A deadline only counts while it is still ahead.

    A period end that has already passed dates nothing: it would either kill
    the bundle the customer just paid for, or (if forced through) be a
    fabricated deadline. Undated is the honest state — the next subscription
    event carries the real period and :func:`_stamp_subscription_period`
    stamps it on.
    """
    if value is None:
        return None
    return value if value > timezone.now() else None


def _provider_id(value) -> Optional[str]:
    """A provider id from a bare string or an expanded object, else None."""
    if isinstance(value, dict):
        value = value.get("id")
    return value if isinstance(value, str) and value else None


def _invoice_subscription_id(obj: dict) -> Optional[str]:
    """The subscription an invoice bills, whichever API version shaped it.

    Stripe API versions before 2025-03-31 put it at the top level
    (``invoice.subscription``). From that version on the field is gone and
    the id lives at ``invoice.parent.subscription_details.subscription``,
    and on each line at ``line.parent.subscription_item_details
    .subscription``. The account's API version decides which shape a
    webhook carries, and it changes on the provider's side without a
    deploy here — so every shape is read, newest first.

    Reading only the old field is not a crash: the renewal handler sees
    "no subscription", returns, and the paid month is never granted, with
    every webhook recorded as processed.
    """
    found = _provider_id(obj.get("subscription"))
    if found:
        return found
    parent = obj.get("parent") or {}
    found = _provider_id((parent.get("subscription_details") or {}).get("subscription"))
    if found:
        return found
    for line in (obj.get("lines") or {}).get("data") or []:
        line_parent = line.get("parent") or {}
        for key in ("subscription_item_details", "invoice_item_details"):
            found = _provider_id((line_parent.get(key) or {}).get("subscription"))
            if found:
                return found
        found = _provider_id(line.get("subscription"))
        if found:
            return found
    return None


def _invoice_period_end(obj: dict):
    """The service period a renewal invoice covers, as a datetime or None.

    Read from the invoice's own line item first: at the moment
    ``invoice.paid`` fires, the local Subscription row still carries the
    period that just ENDED — Stripe's ``customer.subscription.updated`` has
    not necessarily landed yet — so trusting the stored period would expire
    the renewal's credits the instant they were granted.
    """
    lines = ((obj.get("lines") or {}).get("data") or [])
    for line in lines:
        end = _epoch_to_datetime((line.get("period") or {}).get("end"))
        if end is not None:
            return end
    return _epoch_to_datetime(obj.get("period_end"))


def _invoice_period_start(obj: dict):
    """The other end of :func:`_invoice_period_end`, read the same way.

    Announced on ``payment.completed`` so a receipt can say which month the
    money bought. A subscriber charged on the 9th has no way to tell a
    renewal from a duplicate charge without it.
    """
    lines = ((obj.get("lines") or {}).get("data") or [])
    for line in lines:
        start = _epoch_to_datetime((line.get("period") or {}).get("start"))
        if start is not None:
            return start
    return _epoch_to_datetime(obj.get("period_start"))


#: What the provider calls the first invoice of a subscription. The checkout
#: that opens a plan pays it, so the checkout's own fact carries this reason
#: and the invoice event with it is skipped (see :func:`handle_invoice_paid`).
_CHECKOUT_BILLING_REASON = "subscription_create"


def _invoice_reason(obj: dict) -> dict:
    """``billing_reason`` and ``attempt_count`` of an invoice, the known ones only.

    Lets a reader tell a renewal (``subscription_cycle``) from a plan change
    invoiced at once (``subscription_update``) or a manual charge, and a
    first-try payment from one that succeeded on a retry. Written to the
    ledger row and onto ``payment.completed`` under the same keys.
    """
    out = {}
    reason = obj.get("billing_reason")
    if isinstance(reason, str) and reason:
        out["billing_reason"] = reason
    attempts = obj.get("attempt_count")
    if isinstance(attempts, int) and not isinstance(attempts, bool):
        out["attempt_count"] = attempts
    return out


#: Ledger metadata key mapping each payment that paid a plan invoice — a
#: payment intent id, or a charge id when the payment has no intent — to
#: the amount it paid, in minor units. A provider invoice can be paid in
#: several partial payments, so this is a map that only grows, never one id.
#: Read ONLY to tie a refund or dispute FACT to its payment
#: (:func:`_payment_transactions`); the clawback matches
#: ``stripe_invoice_id`` / ``stripe_payment_intent`` / ``stripe_charge_id``
#: (:func:`_provider_ref_condition`) and never this key, so recording it does
#: not change which payments a refund claws credits back from.
PAID_BY = "paid_by"


def _invoice_payment_ref(obj: dict) -> Optional[tuple[str, str, int]]:
    """``(invoice_id, payment_id, amount_paid)`` of a paid InvoicePayment.

    ``payment_id`` is the payment intent, or the charge for a payment that
    has none. ``None`` for anything not paid or not naming both ends.
    """
    if not isinstance(obj, dict) or obj.get("status") != "paid":
        return None
    payment = obj.get("payment") or {}
    payment_id = _provider_id(payment.get("payment_intent")) or _provider_id(
        payment.get("charge")
    )
    invoice_id = _provider_id(obj.get("invoice"))
    if not payment_id or not invoice_id:
        return None
    amount = obj.get("amount_paid")
    return invoice_id, payment_id, amount if isinstance(amount, int) else 0


def _stamp_paid_by(invoice_id: str, paid_by: dict) -> int:
    """Merge ``paid_by`` into every payment row of ``invoice_id``.

    Runs inside the caller's transaction; each row is re-read under lock so
    two partial payments landing at once both survive. Returns how many
    rows were found.
    """
    rows = Transaction.objects.select_for_update().filter(
        metadata__stripe_invoice_id=invoice_id,
        credits_delta__gte=0,
        type__in=(TransactionType.CREDIT_PURCHASE, TransactionType.SUBSCRIPTION_BONUS),
    )
    found = 0
    for row in rows.order_by("created_at", "id"):
        found += 1
        current = dict((row.metadata or {}).get(PAID_BY) or {})
        merged = {**current, **paid_by}
        if merged != current:
            row.metadata = {**(row.metadata or {}), PAID_BY: merged}
            row.save(update_fields=["metadata"])
    return found


def _recorded_invoice_payments(invoice_id: Optional[str]) -> dict:
    """``paid_by`` for ``invoice_id`` from ``invoice_payment.paid`` events
    already received — they may arrive before the invoice's own event."""
    if not invoice_id:
        return {}
    out = {}
    for payload in StripeWebhookEvent.objects.filter(
        event_type="invoice_payment.paid",
        payload__data__object__invoice=invoice_id,
    ).values_list("payload", flat=True):
        ref = _invoice_payment_ref(((payload or {}).get("data") or {}).get("object"))
        if ref is not None:
            out[ref[1]] = ref[2]
    return out


def _stamp_recorded_after_commit(invoice_id: Optional[str]) -> None:
    """Re-read stored ``invoice_payment.paid`` events once the row commits.

    Closes the window between :func:`_recorded_invoice_payments` and the
    commit of the row that read it: an ``invoice_payment.paid`` handled in
    that window could not see the row and stamped nothing. Its event row was
    committed before its handler ran, so this read after commit finds it.
    Idempotent: stamping merges.
    """
    if not invoice_id:
        return

    def stamp():
        paid_by = _recorded_invoice_payments(invoice_id)
        if paid_by:
            with transaction.atomic():
                _stamp_paid_by(invoice_id, paid_by)

    transaction.on_commit(stamp, robust=True)


@transaction.atomic
def handle_invoice_payment_paid(event: dict) -> None:
    """``invoice_payment.paid`` → record which payment paid which invoice.

    The invoice's own events do not say which payment intent or charge paid
    it on provider API versions from 2025-03-31, and a charge no longer
    names its invoice; this event is the one link between them. It changes
    no balance and emits nothing: it only lets a later refund or dispute of
    that payment be attributed (:data:`PAID_BY`). When the invoice's row
    does not exist yet, the row picks the link up from this stored event
    when it is written (:func:`_recorded_invoice_payments`).
    """
    ref = _invoice_payment_ref(((event.get("data") or {}).get("object")))
    if ref is None:
        return
    invoice_id, payment_id, amount = ref
    _stamp_paid_by(invoice_id, {payment_id: amount})


def _invoice_document_url(obj: dict) -> str:
    """Stripe's own hosted document for an invoice, or ``""``.

    The hosted page before the PDF: it renders in a browser, it is what
    Stripe's own receipt emails link to, and it does not force a download on
    a phone. ``""`` when the payload carries neither — the receipt then goes
    out without a button rather than not going out, because an amount and an
    item is already a complete letter.

    NOTE for the checkout path: a ``checkout.session.completed`` payload
    carries no document URL at all (only an invoice ID, and for one-off
    package payments not even that). Retrieving one would mean an outbound
    Stripe call inside the webhook's atomic block — a new failure mode in
    the one place that must not acquire one. So package receipts carry no
    link, and the provider-side receipt setting is the right fix for that
    half.
    """
    for key in ("hosted_invoice_url", "invoice_pdf", "receipt_url"):
        value = obj.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _stamp_subscription_period(sub: Subscription) -> int:
    """Date the subscription lots that were granted before the period was known.

    ``checkout.session.completed`` grants the first bundle from a session
    payload that carries no billing period, so that lot starts undated. The
    very next event (``customer.subscription.created/updated``) does carry
    it. Without this, every subscriber's first month is a bundle that never
    expires — the exact leak the two-pool design exists to prevent.
    """
    if not sub.current_period_end or not sub.stripe_subscription_id:
        return 0
    lots = CreditLot.objects.filter(
        source=LotSource.SUBSCRIPTION,
        expires_at__isnull=True,
        credits_remaining__gt=0,
        granting_transaction__metadata__stripe_subscription_id=(
            sub.stripe_subscription_id
        ),
    )
    if sub.user_id is None:
        # A detached row (merge). Its lots can only sit in wallets without
        # an owner, which no spending path locks; locking every ownerless
        # wallet here would serialise unrelated work for nothing.
        return lots.filter(wallet__user_id__isnull=True).update(
            expires_at=sub.current_period_end
        )
    # Lots are written under their wallet's lock (MODULE.md, lock order).
    # Only an existing wallet: no wallet means no lots to stamp, and
    # _lock_wallet would create one.
    wallet = (
        Wallet.objects.select_for_update().filter(user_id=sub.user_id).first()
    )
    if wallet is None:
        return 0
    return lots.filter(wallet=wallet).update(expires_at=sub.current_period_end)


def _stripe_period(obj: dict) -> tuple[Optional[datetime], Optional[datetime]]:
    """``(current_period_start, current_period_end)`` of a Stripe
    subscription object, wherever this API version keeps them.

    Stripe MOVED these two fields. Up to ``2025-03-31.basil`` they sat on
    the subscription; from it they live on each subscription ITEM, because
    a subscription with several items can bill them on different cycles.
    A reader that only knows the old place does not fail — it finds
    nothing, every time, and writes NULL periods forever while the webhook
    log shows every event received and processed. That is what this
    deployment had: three paid subscriptions, twenty-one events, zero
    errors, and no period on any row (Stripe ``api_version``
    ``2026-06-24.dahlia``).

    Both places are read, newest-first, because one library serves
    deployments pinned to either side of that change. With several items
    the WIDEST window wins: the subscription is owed service until its
    last item's period ends, and the credits it granted must not expire
    before then.
    """
    start = _epoch_to_datetime(obj.get("current_period_start"))
    end = _epoch_to_datetime(obj.get("current_period_end"))
    items = (obj.get("items") or {}).get("data") or []
    for item in items:
        if not isinstance(item, dict):
            continue
        item_start = _epoch_to_datetime(item.get("current_period_start"))
        if item_start is not None and (start is None or item_start < start):
            start = item_start
        item_end = _epoch_to_datetime(item.get("current_period_end"))
        if item_end is not None and (end is None or item_end > end):
            end = item_end
    return start, end


def _apply_stripe_period(sub: Subscription, obj: dict) -> list[str]:
    """Populate ``current_period_{start,end}`` on *sub* from a Stripe
    subscription object. Returns the names of the fields that actually
    changed, for ``save(update_fields=...)``.

    Only overwrites a field when the source carries a real timestamp — a
    missing period leaves the prior value intact rather than nulling it.
    """
    changed: list[str] = []
    start, end = _stripe_period(obj)
    if start is not None and start != sub.current_period_start:
        sub.current_period_start = start
        changed.append("current_period_start")
    if end is not None and end != sub.current_period_end:
        sub.current_period_end = end
        changed.append("current_period_end")
    return changed


def _apply_stripe_cancellation(sub: Subscription, obj: dict) -> list[str]:
    """Mirror the provider's cancellation intent onto *sub*.

    ``cancel_at_period_end`` is the fact that has no local equivalent: a
    subscriber who cancels stays ``status='active'`` at Stripe for the
    whole remaining period, so without this flag the local row is
    indistinguishable from one nobody touched. ``canceled_at`` is Stripe's
    own timestamp for when the cancellation was REQUESTED, which is what
    ``cancelled_at`` has always meant here.

    A payload that says nothing about cancellation leaves both alone.
    """
    changed: list[str] = []
    flag = obj.get("cancel_at_period_end")
    if isinstance(flag, bool) and flag != sub.cancel_at_period_end:
        sub.cancel_at_period_end = flag
        changed.append("cancel_at_period_end")
    cancelled = _epoch_to_datetime(obj.get("canceled_at"))
    if cancelled is not None and cancelled != sub.cancelled_at:
        sub.cancelled_at = cancelled
        changed.append("cancelled_at")
    elif cancelled is None and flag is False and sub.cancelled_at is not None:
        # The subscriber changed their mind at the provider (Stripe clears
        # canceled_at when a cancel_at_period_end is undone). Leaving the
        # local timestamp behind marks a live subscription cancelled.
        sub.cancelled_at = None
        changed.append("cancelled_at")
    return changed


def _announce_extras(**values) -> dict:
    """Drop the keys whose value is absent, and ISO-format the datetimes.

    A comm payload says what is KNOWN. Emitting ``"invoice_url": null``
    and ``"period_end": null`` because this particular webhook did not carry
    them makes every consumer write the same "is it null" branch and makes
    the schema's optional keys meaningless — so an unknown fact is an absent
    key, which is what ``payment.completed``'s existing optional ``package``
    / ``plan`` already do.
    """
    out = {}
    for key, value in values.items():
        if value in (None, ""):
            continue
        out[key] = value.isoformat() if hasattr(value, "isoformat") else value
    return out


def _announce_payment(*, user, txn: Transaction, amount_cents: int, currency: str, **extra) -> None:
    """Emit payment.completed + send the payment_completed signal.

    Called inside the webhook's atomic block: the comm event goes through
    the transactional outbox, so it leaves iff the transaction commits.
    """
    emit(
        "payment.completed",
        {
            "user_id": str(user.id),
            "amount_cents": int(amount_cents or 0),
            "currency": currency,
            "transaction_id": str(txn.id),
            "created_at": txn.created_at.isoformat(),
            **extra,
        },
        key=str(user.id),
    )
    payment_completed.send(
        sender=Transaction, user=user, credits=txn.credits_delta, transaction=txn
    )


def _announce_subscription(sub: Subscription) -> None:
    """Emit subscription.changed + send the subscription_changed signal.

    ``current_period_end`` carries the real renewal/expiry moment whenever it
    is known — the provider webhooks that hand us a subscription object
    (``customer.subscription.created/updated/deleted``) populate it via
    :func:`_apply_stripe_period`. It stays ``null`` only at the
    ``checkout.session.completed`` milestone, whose session payload does not
    yet carry a billing period; the immediately-following
    ``customer.subscription.created`` event fills it in. ``null`` therefore
    means "not yet known", never a fabricated zero timestamp.
    """
    emit(
        "subscription.changed",
        {
            "user_id": str(sub.user_id),
            "plan": sub.plan,
            "status": sub.status,
            "current_period_end": sub.current_period_end.isoformat()
            if sub.current_period_end
            else None,
            # The one state a consumer cannot infer from the other three.
            # A subscriber who has cancelled stays `status="active"` until
            # the period runs out, so a consumer reading only `status` sees
            # a live subscription and says nothing — which is exactly how
            # two paying customers reached a cancellation date nobody had
            # told them about (0.14.0). Always present, never guessed.
            "cancel_at_period_end": bool(sub.cancel_at_period_end),
        },
        key=str(sub.user_id),
    )
    subscription_changed.send(sender=Subscription, subscription=sub)


# ─── Grant guards ──────────────────────────────────────────


#: Checkout payment states in which the money is actually settled. Stripe
#: also completes a session whose asynchronous payment method has not
#: cleared (``unpaid``) — granting on that is granting on a promise.
_SETTLED_PAYMENT_STATUSES = frozenset({"paid", "no_payment_required"})


def claim_provider_object(*, scope: str, external_id, provider: str = "stripe") -> bool:
    """Claim one provider object for a grant. False = someone got there first.

    Runs in its own savepoint so the loser of the race can return quietly
    instead of poisoning the caller's transaction with a failed insert.
    Callers must invoke this inside the transaction that performs the
    grant, so the claim and the credit commit or roll back together.
    """
    if not external_id:
        # No stable identity to deduplicate on. Refusing is the safe half
        # of the choice: a repeat delivery would otherwise credit again.
        logger.error("provider grant claim without an external id (scope=%s)", scope)
        return False
    try:
        with transaction.atomic():
            ProviderGrant.objects.create(
                provider=provider, scope=scope, external_id=str(external_id)
            )
    except IntegrityError:
        logger.info("provider object %s:%s already granted", scope, external_id)
        return False
    return True


def _reconcile_checkout_session(
    obj: dict,
    *,
    expected_mode: str,
    expected_currency: str,
    expected_amount_cents: int | None,
) -> str | None:
    """Reason the session contradicts what we sold, or None when it matches.

    The grant is driven by ``metadata`` we set at session creation, so the
    only defence against a session that says something else is to compare
    it with the server-side catalog entry the metadata names. A missing
    field counts as a mismatch: "the provider did not say" must not read
    as "yes".

    ``expected_amount_cents`` is ``None`` for subscription mode — the first
    invoice of a subscription legitimately differs from the sticker price
    (trial, proration), and the recurring amount is governed by the
    provider's own price object plus the renewal invoices.
    """
    from .conf import strict_checkout_reconciliation

    if not strict_checkout_reconciliation():
        return None
    mode = obj.get("mode")
    if mode != expected_mode:
        return f"mode {mode!r} != expected {expected_mode!r}"
    payment_status = obj.get("payment_status")
    if payment_status not in _SETTLED_PAYMENT_STATUSES:
        return f"payment_status {payment_status!r} is not settled"
    currency = (obj.get("currency") or "").lower()
    if currency != expected_currency.lower():
        return f"currency {currency!r} != expected {expected_currency.lower()!r}"
    if expected_amount_cents is None:
        return None
    charged = obj.get("amount_total")
    if not isinstance(charged, int) or isinstance(charged, bool):
        return f"amount_total {charged!r} is not an integer"
    # A coupon lowers amount_total legitimately; the discount Stripe
    # reports is what makes the sum comparable to the catalog price again.
    discount = (obj.get("total_details") or {}).get("amount_discount") or 0
    if not isinstance(discount, int) or isinstance(discount, bool):
        return f"total_details.amount_discount {discount!r} is not an integer"
    if charged + discount != expected_amount_cents:
        return (
            f"amount_total {charged} + discount {discount} != catalog price "
            f"{expected_amount_cents}"
        )
    return None


def _record_payment_without_credits(
    *, user, amount_cents, description: str, metadata: dict
) -> Optional[Transaction]:
    """The ledger row for money received that bought no credits, or None.

    A plan that bundles no credits is still paid for, and the payment's fact
    (``payment.completed``) promises a ``transaction_id`` a consumer can look
    up — the receipt subscriber is keyed on it. So the payment gets the same
    row a credit-bundling plan's payment gets (``SUBSCRIPTION_BONUS``, with
    ``amount_cents``), with ``credits_delta = 0`` and no lot: the wallet's
    lots, its cached balance and ``reconcile_wallet_balances`` are untouched,
    and the clawback path, which only reads rows that granted credits, never
    finds it.

    None when nothing was paid (a trial or a fully discounted invoice): no
    money, no credits, nothing to record.
    """
    if not isinstance(amount_cents, int) or isinstance(amount_cents, bool) or amount_cents <= 0:
        return None
    now = timezone.now()
    wallet = _lock_wallet(user)
    _expire_due_lots(wallet, now=now)
    balance = _sync_balance(wallet, now=now)
    return Transaction.objects.create(
        wallet=wallet,
        lot=None,
        type=TransactionType.SUBSCRIPTION_BONUS,
        amount_cents=amount_cents,
        credits_delta=0,
        balance_after=balance,
        description=description,
        metadata=_clean_metadata(metadata),
    )


# ─── Webhook handlers ──────────────────────────────────────
#
# Every handler below is `@transaction.atomic`, and that is a property of
# the handler, not of the view that usually calls it. Each one mutates and
# then emits, and the outbox guarantee — the event leaves iff the mutation
# commits — holds only while both happen in ONE transaction. The webhook
# view supplies such a block (views.py), so for a long time these functions
# were correct by the grace of their caller; a second caller that did not
# know that (the simulated purchase, 0.18.1) reproduced the defect in one
# line. The atomic belongs where the emit is, so no caller can take it away
# and nesting inside the view's block stays a free savepoint.


def _lock_subscription_for_plan_checkout(
    user, obj: dict, *, package_slug, plan_slug
) -> Optional[Subscription]:
    """Lock the buyer's subscription row before the session is claimed.

    Lock order (MODULE.md): the subscription row before the
    ``checkout_session`` claim and before any wallet. Taken only when the
    plan branch of :func:`handle_checkout_completed` can reach the row: a
    known plan whose session reconciles and no catalogue package (a package
    branch claims the session first, so the plan branch never writes).

    A first purchase has no row; it is created here so that it can be
    locked. Returns that new row, so that :func:`handle_checkout_completed`
    can delete it whenever the handler ends without writing it; ``None``
    when the row already existed or no lock was taken.
    """
    if package_slug and package_slug in CREDIT_PACKAGES_BY_SLUG:
        return None
    plan_entry = get_plan(plan_slug)
    if plan_entry is None:
        return None
    if _reconcile_checkout_session(
        obj,
        expected_mode="subscription",
        expected_currency=plan_entry.currency,
        expected_amount_cents=None,
    ):
        return None
    sub, created = Subscription.objects.get_or_create(user=user)
    _lock_subscriptions_of(user.pk)
    return sub if created else None


@dataclass
class _PlanCheckoutRow:
    """A subscription row the checkout handler created only to lock it."""

    created: Optional[Subscription] = None
    written: bool = False


@transaction.atomic
def handle_checkout_completed(event: dict) -> None:
    """Award credits for a one-off package purchase."""
    plan_row = _PlanCheckoutRow()
    _apply_checkout_completed(event, plan_row)
    # Every return of the handler that did not write the row it created
    # (a lost claim, a refusal) leaves nothing behind.
    if plan_row.created is not None and not plan_row.written:
        plan_row.created.delete()
    _forget_plan_checkout_session(event)


def _apply_checkout_completed(event: dict, plan_row: _PlanCheckoutRow) -> None:
    obj = event["data"]["object"]
    metadata = obj.get("metadata") or {}
    user_id = metadata.get("user_id")
    package_slug = metadata.get("package")
    plan_slug = metadata.get("plan")
    session_id = obj.get("id")
    # Stripe metadata values are strings on the wire; a real session never
    # carries this key at all.
    simulated = str(metadata.get("simulated", "")).lower() in ("1", "true", "yes")
    if not user_id:
        logger.warning("checkout.session.completed without user_id")
        return
    User = _get_user_model()

    user = User.objects.filter(id=user_id).first()
    if not user:
        logger.warning("checkout.session.completed: user %s not found", user_id)
        return
    # Ownership: the session names its buyer twice, and the two must agree
    # before either one is used to pick a wallet.
    reference = obj.get("client_reference_id")
    if reference and str(reference) != str(user_id):
        logger.error(
            "checkout session %s: client_reference_id %s contradicts "
            "metadata user_id %s — refusing to grant",
            session_id,
            reference,
            user_id,
        )
        return
    plan_row.created = _lock_subscription_for_plan_checkout(
        user, obj, package_slug=package_slug, plan_slug=plan_slug
    )
    if package_slug and package_slug in CREDIT_PACKAGES_BY_SLUG:
        pkg = CREDIT_PACKAGES_BY_SLUG[package_slug]
        mismatch = _reconcile_checkout_session(
            obj,
            expected_mode="payment",
            expected_currency=pkg.currency,
            expected_amount_cents=pkg.price_cents,
        )
        if mismatch:
            logger.error(
                "checkout session %s does not match package %r (%s) — "
                "refusing to grant credits",
                session_id,
                pkg.slug,
                mismatch,
            )
            return
        if not claim_provider_object(
            scope=ProviderGrant.SCOPE_CHECKOUT_SESSION, external_id=session_id
        ):
            return
        txn = credit(
            user=user,
            credits=pkg.credits,
            type=TransactionType.CREDIT_PURCHASE,
            # Bought with a card: this money does not evaporate at the end of
            # a billing period the buyer never subscribed to.
            source=LotSource.PURCHASE,
            expires_at=None,
            description=f"Purchase: {pkg.name}",
            amount_cents=pkg.price_cents,
            metadata={
                "package": pkg.slug,
                "stripe_session_id": obj.get("id"),
                # The refund path knows the payment intent, never the
                # session: `charge.refunded` carries the charge and its
                # intent, so the intent is what makes the grant findable
                # when the money is taken back (see _grant_transactions).
                "stripe_payment_intent": obj.get("payment_intent"),
                # A FLAG, not a naming convention (see
                # simulate_checkout_completed). `Transaction.metadata` is the
                # column that carries it.
                #
                # ALWAYS WRITTEN, including `False` for a real purchase, and
                # that is not tidiness. `exclude(metadata__simulated=True)`
                # over a JSONField ALSO drops every row where the key is
                # ABSENT — so the obvious revenue query silently discards
                # real money. A test caught it here; nothing would have
                # caught it in production except a revenue number that was
                # quietly too low. With the key always present on a purchase
                # row, "real money" is the positive filter
                # `metadata__simulated=False`, which has no null trap. Rows
                # written before 0.18.0 have no key at all — use
                # `services.real_money(qs)`, which handles both.
                "simulated": bool(simulated),
            },
        )
        _announce_payment(
            user=user,
            txn=txn,
            amount_cents=pkg.price_cents,
            currency=pkg.currency.lower(),
            package=pkg.slug,
            # Travels ON THE FACT, because the consumers that must exclude it
            # live in other services and see only this payload. The ad
            # conversion reporter is the one that matters: it refuses
            # synthetic USER IDS, and a staff member's id is a real uuid4, so
            # without this a simulated purchase would be reported to an
            # advertising platform under a real campaign.
            **({"simulated": True} if simulated else {}),
        )
    plan_entry = get_plan(plan_slug)
    if plan_entry is not None:
        mismatch = _reconcile_checkout_session(
            obj,
            expected_mode="subscription",
            expected_currency=plan_entry.currency,
            expected_amount_cents=None,
        )
        if mismatch:
            logger.error(
                "checkout session %s does not match plan %r (%s) — "
                "refusing to grant the plan",
                session_id,
                plan_slug,
                mismatch,
            )
            return
        if not claim_provider_object(
            scope=ProviderGrant.SCOPE_CHECKOUT_SESSION, external_id=session_id
        ):
            return
        defaults = {
            "plan": plan_slug,
            "status": SubscriptionStatus.ACTIVE,
            "stripe_customer_id": obj.get("customer"),
            "stripe_subscription_id": obj.get("subscription"),
        }
        existing = Subscription.objects.filter(user=user).first()
        when = provider_event_time(event)
        session_sub = _provider_id(obj.get("subscription"))
        current_sub = existing.stripe_subscription_id if existing is not None else None
        names_this = bool(current_sub) and current_sub == session_sub
        action, duplicate, measured = "adopt", None, None
        if current_sub and session_sub and not names_this:
            action, duplicate, measured = _second_subscription_decision(
                existing, obj, plan_slug
            )
        keep_row = action == "keep" or (
            duplicate is not None and duplicate.kept == current_sub
        )
        if keep_row:
            sub = existing
        elif names_this and _is_stale_lifecycle_event(existing, event, "active"):
            # The checkout is older than a lifecycle event already applied —
            # the subscription has moved on (cancelled, past_due) since this
            # session completed. Grant the credits it paid for, but do not
            # resurrect the status it had at the time.
            note_stale_event()
            logger.warning(
                "checkout session %s is older (%s) than the provider state "
                "already applied to subscription %s (%s) — granting the "
                "purchase, leaving status %r alone",
                session_id,
                when,
                existing.id,
                existing.last_provider_event_at,
                existing.status,
            )
            defaults.pop("status")
        elif names_this:
            if when is not None:
                previous = existing.last_provider_event_at
                defaults["last_provider_event_at"] = max(when, previous or when)
        else:
            # The row starts naming this subscription. The provider clock
            # belongs to a subscription, so it restarts at this event; the
            # previous subscription's cancellation and period are not this
            # one's (its period arrives below, from the parked measurement).
            defaults["last_provider_event_at"] = when
            if current_sub:
                defaults.update(
                    cancel_at_period_end=False,
                    cancelled_at=None,
                    current_period_start=None,
                    current_period_end=None,
                )
        if not keep_row:
            sub, _ = Subscription.objects.update_or_create(user=user, defaults=defaults)
            plan_row.written = True
            # Stripe does not promise event order: the subscription event that
            # carries the billing period can land BEFORE this checkout. When it
            # did, its period is parked under the subscription id — claim it
            # now, before the grant below reads current_period_end, or the
            # bundle is created undated and nothing ever dates it.
            _apply_pending_period(sub)
        granted_for = sub.stripe_subscription_id
        period_end = sub.current_period_end
        if keep_row:
            # The session's subscription is not the row's: its bundle is
            # dated from its own measured period, which no later event of
            # it will bring (they are dropped).
            granted_for = session_sub
            period_end = _take_parked_period_end(session_sub, measured)
        duplicate_meta = {}
        if duplicate is not None:
            session_lost = duplicate.loser == session_sub
            duplicate_meta["duplicate_of"] = (
                duplicate.kept if session_lost else duplicate.loser
            )
            other_plan = duplicate.kept_plan if session_lost else duplicate.loser_plan
            if other_plan:
                duplicate_meta["duplicate_of_plan"] = other_plan
        # Initial monthly credit grant for plans that bundle credits.
        monthly = plan_entry.monthly_credits_included
        # What the first invoice actually charged (coupon, trial and
        # proration included) — the row is where a ledger reader learns this
        # bundle was paid for, and how much.
        charged = obj.get("amount_total")
        if not isinstance(charged, int) or isinstance(charged, bool):
            charged = plan_entry.price_cents
        first_invoice = _provider_id(obj.get("invoice"))
        paid_by = _recorded_invoice_payments(first_invoice)
        session_intent = _provider_id(obj.get("payment_intent"))
        if session_intent:
            paid_by[session_intent] = charged
        txn = None
        if not monthly:
            txn = _record_payment_without_credits(
                user=user,
                amount_cents=charged,
                description=f"Plan payment: {plan_slug}",
                metadata={
                    "plan": plan_slug,
                    "stripe_subscription_id": granted_for,
                    "stripe_invoice_id": first_invoice,
                    "stripe_session_id": obj.get("id"),
                    "billing_reason": _CHECKOUT_BILLING_REASON,
                    **({PAID_BY: paid_by} if paid_by else {}),
                    **duplicate_meta,
                },
            )
        else:
            txn = credit(
                user=user,
                credits=monthly,
                type=TransactionType.SUBSCRIPTION_BONUS,
                amount_cents=charged,
                # The plan's bundle lives as long as the period that pays for
                # it. The checkout session does not carry that period yet —
                # ``_stamp_subscription_period`` dates the lot from the
                # subscription event that arrives moments later.
                source=LotSource.SUBSCRIPTION,
                expires_at=_future_or_none(period_end),
                description=f"Plan bonus: {plan_slug}",
                metadata={
                    "plan": plan_slug,
                    "stripe_subscription_id": granted_for,
                    # The first period's invoice, when the session names it:
                    # `invoice.paid` skips subscription_create, so without
                    # this the opening bundle is the one grant a refund of
                    # the first month could not find.
                    "stripe_invoice_id": first_invoice,
                    "stripe_session_id": obj.get("id"),
                    "billing_reason": _CHECKOUT_BILLING_REASON,
                    **({PAID_BY: paid_by} if paid_by else {}),
                    **duplicate_meta,
                },
            )
        if txn is not None:
            _stamp_recorded_after_commit(first_invoice)
            _announce_payment(
                user=user,
                txn=txn,
                amount_cents=charged,
                currency=plan_entry.currency.lower(),
                plan=plan_slug,
                **_announce_extras(
                    invoice_id=_provider_id(obj.get("invoice")),
                    billing_reason=_CHECKOUT_BILLING_REASON,
                ),
            )
        if not keep_row:
            _announce_subscription(sub)
        if duplicate is not None:
            _record_duplicate(
                user=user,
                loser=duplicate.loser,
                kept=duplicate.kept,
                kept_plan=duplicate.kept_plan,
                loser_plan=duplicate.loser_plan,
                rule=duplicate.rule,
                session_id=session_id,
            )


def real_money(queryset):
    """Narrow a Transaction queryset to rows where money actually arrived.

    Use this rather than writing the filter by hand. ``exclude(
    metadata__simulated=True)`` looks correct and is not: over a JSONField it
    also drops every row whose metadata has no ``simulated`` key, which is
    every purchase written before 0.18.0 — so the obvious query silently
    reports less revenue than there was, and nothing goes red.

    Two shapes are legitimate here and both mean real money: the key set to
    ``False`` (written from 0.18.0 on) and the key absent (older rows).

    Comped credits (``metadata["comped"]``, 0.21.0) are excluded the same
    careful way: an operator's upgrade window grants credits nobody paid
    for, and counting them as sales overstates the month.
    """
    from django.db.models import Q

    return queryset.filter(
        (Q(metadata__simulated=False) | ~Q(metadata__has_key="simulated"))
        & (Q(metadata__comped=False) | ~Q(metadata__has_key="comped"))
    )


def simulate_checkout_completed(*, user, package: str, actor: str) -> dict:
    """A staff member's purchase, without the card. Runs the REAL path.

    WHAT THIS IS FOR. Staff have to be able to exercise the product the way a
    customer meets it, and "buy credits" is the one step they cannot take:
    it ends at a card. The alternative people reach for is a mock payment
    provider behind an environment flag, which is banned in this fleet for
    good reason — a deployment then behaves differently because of a setting,
    and the difference is invisible in the code path.

    So this is gated on WHO, never on a setting. The caller must already have
    established that the user may do it (the view checks ``is_staff``); this
    function's contribution is that everything after the "return from Stripe"
    is the SAME code a real purchase runs: the ownership check, the catalogue
    reconciliation, the one-grant-per-session claim, ``credit()``, the ledger
    row, the lot, and ``payment.completed`` with its notification. A shortcut
    that credited the wallet directly would exercise none of it, and the
    exercising is the entire point.

    IT IS MARKED, AND THE MARK IS A FLAG. ``Transaction.metadata["simulated"]``
    is the column, and the same key rides on the emitted ``payment.completed``
    so consumers in other services — which see only the payload — can exclude
    it too. The account is a REAL person's, so nothing about the id can be
    used to tell a simulated purchase from a paid one; only the flag can.

    Returns ``{"transaction_id", "credits", "balance", "session_id"}``.
    """
    pkg = CREDIT_PACKAGES_BY_SLUG.get(package)
    if pkg is None:
        raise ValueError(f"unknown credit package {package!r}")

    # Shaped exactly like the session Stripe sends back, because it is fed to
    # the same handler — including the fields the reconciliation checks, which
    # would otherwise refuse the grant.
    session_id = f"cs_simulated_{uuid4().hex}"
    session = {
        "id": session_id,
        "mode": "payment",
        "payment_status": "paid",
        "status": "complete",
        "currency": pkg.currency.lower(),
        "amount_total": pkg.price_cents,
        "client_reference_id": str(user.id),
        "payment_intent": None,
        "metadata": {
            "user_id": str(user.id),
            "package": pkg.slug,
            "simulated": "true",
            "simulated_by": actor,
        },
    }
    logger.warning(
        "SIMULATED purchase: %s credits (package %r) for user %s, by %s — no "
        "money moved; the ledger row and payment.completed carry simulated=true",
        pkg.credits, pkg.slug, user.id, actor,
    )
    # ATOMIC, because the real path is. `handle_checkout_completed` emits
    # `payment.completed` through the transactional outbox, and the outbox's
    # whole guarantee is that the row commits IFF the mutation it describes
    # commits. The webhook view supplies that block; calling the handler
    # directly did not, and stapel-core said so on the stand —
    # "emit('payment.completed') called outside transaction.atomic(): the
    # outbox row commits detached from the mutation it describes". A
    # simulation that announces a purchase it might not have made is not a
    # simulation of the real path.
    with transaction.atomic():
        handle_checkout_completed({"data": {"object": session}})

    txn = (
        Transaction.objects.filter(
            wallet__user=user, metadata__stripe_session_id=session_id
        )
        .order_by("-created_at")
        .first()
    )
    wallet = get_or_create_wallet(user)
    wallet.refresh_from_db()
    return {
        "transaction_id": str(txn.id) if txn else None,
        "credits": txn.credits_delta if txn else 0,
        "balance": wallet.balance,
        "session_id": session_id,
    }


@transaction.atomic
def handle_invoice_paid(event: dict) -> None:
    """Grant the monthly plan credits on each renewal invoice.

    The initial grant happens in handle_checkout_completed; without this
    handler subscribers receive credits only in month one.
    """
    obj = event["data"]["object"]
    subscription_id = _invoice_subscription_id(obj)
    invoice_id = obj.get("id")
    billing_reason = obj.get("billing_reason") or ""
    if not subscription_id:
        if billing_reason.startswith("subscription"):
            # A subscription invoice whose subscription cannot be read is a
            # payload shape this module does not know, not a one-off sale.
            logger.error(
                "invoice %s (%s) names no subscription this module can read "
                "— the renewal grant is NOT made",
                invoice_id,
                billing_reason,
            )
        return
    # Stripe sends an invoice for the initial checkout too — that grant is
    # already handled by checkout.session.completed.
    if billing_reason == "subscription_create":
        return
    # The credits come from our catalog, but the reason to hand them over is
    # that this invoice was actually settled. An invoice object that carries
    # a status says so itself; anything else (open, draft, uncollectible,
    # void) is a renewal that has not been paid for.
    status = obj.get("status")
    if status is not None and status != "paid":
        logger.warning(
            "invoice %s is %r, not paid — refusing the renewal grant",
            invoice_id,
            status,
        )
        return
    sub = Subscription.objects.filter(stripe_subscription_id=subscription_id).first()
    if sub is None:
        # A subscription that charges beside the one its user's row names: a
        # recorded duplicate, or an orphan its ledger rows or metadata
        # attribute to a user. The money is booked, nothing is granted.
        owner = _duplicate_owner(subscription_id, obj)
        if owner is not None:
            _book_duplicate_renewal(obj, owner, subscription_id)
            return
    plan_entry = get_plan(sub.plan) if sub else None
    if plan_entry is None:
        logger.error(
            "invoice %s paid for subscription %s, but %s — the renewal "
            "grant is NOT made",
            invoice_id,
            subscription_id,
            "no local subscription names it"
            if sub is None
            else f"its plan {sub.plan!r} is not in the catalogue",
        )
        return
    monthly = plan_entry.monthly_credits_included
    # Idempotency per invoice: at-least-once webhook delivery must not
    # double-grant a renewal. Stripe describes one paid invoice with two
    # event types (invoice.paid and invoice.payment_succeeded), so distinct
    # event ids clear the per-event lock and race each other here; the
    # unique claim is what actually serialises them.
    if not claim_provider_object(
        scope=ProviderGrant.SCOPE_INVOICE, external_id=invoice_id
    ):
        return
    amount = obj.get("amount_paid")
    if not isinstance(amount, int) or isinstance(amount, bool):
        amount = plan_entry.price_cents
    reason = _invoice_reason(obj)
    metadata = {
        "plan": sub.plan,
        "stripe_subscription_id": subscription_id,
        "stripe_invoice_id": invoice_id,
        **reason,
    }
    paid_by = _recorded_invoice_payments(invoice_id)
    if paid_by:
        metadata[PAID_BY] = paid_by
    if monthly:
        txn = credit(
            user=sub.user,
            credits=monthly,
            type=TransactionType.SUBSCRIPTION_BONUS,
            amount_cents=amount,
            # The renewal's period end is already in hand (_apply_stripe_period),
            # so the month's bundle expires with the month it belongs to.
            source=LotSource.SUBSCRIPTION,
            expires_at=_future_or_none(
                _invoice_period_end(obj) or sub.current_period_end
            ),
            description=f"Plan renewal: {sub.plan}",
            metadata=metadata,
        )
    else:
        txn = _record_payment_without_credits(
            user=sub.user,
            amount_cents=amount,
            description=f"Plan renewal: {sub.plan}",
            metadata=metadata,
        )
        if txn is None:
            return
    _stamp_recorded_after_commit(invoice_id)
    period_start = _invoice_period_start(obj)
    period_end = _invoice_period_end(obj)
    _announce_payment(
        user=sub.user,
        txn=txn,
        amount_cents=amount,
        currency=(obj.get("currency") or plan_entry.currency).lower(),
        plan=sub.plan,
        # What the renewal receipt needs beyond the money: which month it
        # paid for, and where the document is. Read from the invoice, which
        # is the only payload that knows both.
        **_announce_extras(
            invoice_id=invoice_id,
            invoice_url=_invoice_document_url(obj),
            period_start=period_start,
            period_end=period_end,
        ),
        **reason,
    )


#: Provider status → local status. One table, read by every subscription
#: handler: two copies of it drift the day a status is added.
_STRIPE_STATUS_MAP = {
    "active": SubscriptionStatus.ACTIVE,
    "trialing": SubscriptionStatus.TRIALING,
    "past_due": SubscriptionStatus.PAST_DUE,
    "canceled": SubscriptionStatus.CANCELLED,
    "incomplete": SubscriptionStatus.INCOMPLETE,
    "incomplete_expired": SubscriptionStatus.INCOMPLETE_EXPIRED,
    "unpaid": SubscriptionStatus.UNPAID,
    "paused": SubscriptionStatus.PAUSED,
}


def _map_stripe_status(raw, current=None):
    """Translate a provider status into the local one.

    Every Stripe status is in the table above, so an unmapped value means
    the provider grew one we do not know. The old behaviour — keep
    whatever the row already held — is the worst available: a subscription
    that moved to a status we cannot name goes on reading ``active``, and
    nothing anywhere says so. Keeping the value is still the only safe
    *action* (inventing a status is worse), but it is LOGGED now, so the
    condition is discoverable instead of silent.
    """
    mapped = _STRIPE_STATUS_MAP.get(raw)
    if mapped is not None:
        return mapped
    if raw:
        logger.warning(
            "unknown Stripe subscription status %r — the local row keeps %r. "
            "stapel_billing.services._STRIPE_STATUS_MAP needs an entry.",
            raw,
            current,
        )
    return current


# ─── Provider-time ordering ─────────────────────────────────
#
# Stripe does not promise delivery order, and on a client host it did not
# deliver one: `customer.subscription.created` (status `incomplete`,
# created at T) arrived AFTER `customer.subscription.updated` (status
# `active`, created at T+2). Both types share this module's
# `handle_subscription_updated`, which wrote whatever the payload said in
# DELIVERY order — so the older `incomplete` landed on top of `active`,
# the plan stopped entitling (_GRANTING_SUBSCRIPTION_STATUSES), and a
# paying customer was shown the paywall. Two of six provider-backed
# subscriptions on that host were stuck that way, with every webhook
# received, processed and green.
#
# The rule since 0.20.0: lifecycle state is applied in PROVIDER time, not
# delivery time. An event older than the newest one already applied is
# acknowledged, recorded as processed-and-ignored, logged, and dropped.

#: How far along the provider's lifecycle each status sits. Used ONLY to
#: break a tie between two events carrying the SAME ``created`` second —
#: Stripe stamps whole seconds and a subscription object carries no
#: version of its own, so two payloads can be genuinely indistinguishable
#: in time. When that happens the more advanced status wins, because the
#: lifecycle only ever runs in this direction: a subscription becomes
#: active out of `incomplete`, never the other way round.
LIFECYCLE_RANK = {
    SubscriptionStatus.INCOMPLETE: 0,
    SubscriptionStatus.INCOMPLETE_EXPIRED: 1,
    SubscriptionStatus.TRIALING: 2,
    SubscriptionStatus.ACTIVE: 3,
    SubscriptionStatus.PAST_DUE: 4,
    SubscriptionStatus.UNPAID: 5,
    SubscriptionStatus.PAUSED: 6,
    SubscriptionStatus.CANCELLED: 7,
}

#: Set by a handler that dropped a stale payload; read (and cleared) by
#: the webhook view, which owns the event log row. A ContextVar rather
#: than a return value because the handler signature is a published seam
#: (STRIPE_WEBHOOK_HANDLERS): a host's own handler can call
#: :func:`note_stale_event` and get the same bookkeeping.
_stale_event = contextvars.ContextVar("stapel_billing_stale_event", default=False)


def note_stale_event() -> None:
    """Record that the event being handled was older than the local state."""
    _stale_event.set(True)


def begin_event() -> None:
    """Clear the stale mark before a handler runs (the view calls this)."""
    _stale_event.set(False)


def consume_stale_event() -> bool:
    """True if the handler dropped the event as stale. Clears the mark."""
    value = _stale_event.get()
    _stale_event.set(False)
    return value


def provider_event_time(event: dict) -> Optional[datetime]:
    """The provider's own clock for this event (``created``), or None."""
    return _epoch_to_datetime(event.get("created"))


#: The three outcomes of running one stored event through its handler.
#: ``duplicate`` is not an error: the claim was already marked processed,
#: so there is nothing to run and nothing to record.
EVENT_PROCESSED = "processed"
EVENT_IGNORED_STALE = "ignored_stale"
EVENT_DUPLICATE = "duplicate"
#: About an erased account: the row was deleted, the handler did not run.
EVENT_DROPPED = "dropped"


def apply_stored_event(log, event: Optional[dict] = None) -> str:
    """Run ONE ``StripeWebhookEvent`` row through the handler registry.

    This is the whole of the delivery path that is not HTTP: the lock on
    the idempotency claim, the registry lookup, the handler call, the
    stale mark and the processed mark — one atomic block, so the handler's
    effects and the claim commit together or not at all.

    It lives here rather than inline in ``StripeWebhookView`` because a
    replay that re-implements the wrapping is a second delivery path, and
    two paths drift: one of them ends up without the lock, or marking
    ``processed_at`` on a handler that raised, or forgetting that
    "processed and ignored as stale" is a third outcome. The view passes
    the payload it just verified; a replay passes nothing and the stored
    payload is used (the signature was verified when the row was written,
    and the row is the only copy left once the provider stops retrying).

    Args:
        log: The event row to run. Only its primary key is trusted; the
            row is re-read under ``select_for_update``.
        event: The verified payload, when the caller has one. Defaults to
            the payload stored on the row.

    Returns:
        ``EVENT_PROCESSED``, ``EVENT_IGNORED_STALE``, ``EVENT_DUPLICATE``
        when the claim was already processed, or ``EVENT_DROPPED`` when the
        event is about an erased account (``erased_subjects``).

    Raises:
        Exception: whatever the handler raises. The caller owns what to
            write into ``error`` — the transaction is already rolled back
            by then, so recording it is a separate write.
    """
    from . import erased_subjects
    from .webhooks import get_stripe_handler

    # A handler may carry a `prepare` step that talks to the provider: it
    # runs first, outside this function's transaction, and may raise to
    # have the event redelivered. It must be safe to repeat.
    handler = get_stripe_handler(log.event_type)
    prepare = getattr(handler, "prepare", None)
    if prepare is not None and log.processed_at is None:
        prepare(log.payload if event is None else event)
    with transaction.atomic():
        # Before the event row: an erasure takes this lock first, too.
        erased_subjects.hold_off_erasures(log.payload if event is None else event)
        locked = StripeWebhookEvent.objects.select_for_update().get(pk=log.pk)
        if locked.processed_at is not None:
            return EVENT_DUPLICATE
        payload = locked.payload if event is None else event
        if erased_subjects.is_erased(payload):
            locked.delete()
            return EVENT_DROPPED
        handler = get_stripe_handler(locked.event_type)
        begin_event()
        if handler is not None:
            handler(payload)
        else:
            logger.info("Unhandled Stripe event %s", locked.event_type)
        locked.processed_at = timezone.now()
        # Processed-and-ignored is a third outcome, and it has to be
        # visible: a handler that dropped this payload as OLDER than the
        # state already applied did the right thing, but `processed_at`
        # alone would claim the row now reflects this event. It
        # deliberately does not.
        locked.ignored_stale = consume_stale_event()
        locked.error = ""
        locked.save(update_fields=["processed_at", "ignored_stale", "error"])
        return EVENT_IGNORED_STALE if locked.ignored_stale else EVENT_PROCESSED


@dataclass
class ReplayedEvent:
    """What replaying one stored webhook event did.

    Attributes:
        stripe_event_id: The provider's event id.
        event_type: The provider's event type string.
        received_at: When the row was first written.
        previous_error: The error the row carried before this replay.
        outcome: ``processed`` / ``ignored_stale`` / ``duplicate``, or
            ``pending`` under a dry run, or ``error`` when it failed again.
        error: The failure of THIS replay, when there was one.
    """

    stripe_event_id: str
    event_type: str
    received_at: Optional[datetime] = None
    previous_error: str = ""
    outcome: str = "pending"
    error: Optional[str] = None


def replayable_events(*, event_ids=None, unprocessed: bool = False):
    """The event rows a replay would run, oldest first.

    ``event_ids`` names rows explicitly — including already-processed ones,
    which is what makes "a replay of a processed event is a no-op" a thing
    a caller can actually ask for. ``unprocessed`` selects every row the
    delivery path never finished: no ``processed_at``. Both may be given.
    """
    query = Q(pk__in=[])
    if event_ids:
        query |= Q(stripe_event_id__in=list(event_ids))
    if unprocessed:
        query |= Q(processed_at__isnull=True)
    return StripeWebhookEvent.objects.filter(query).order_by("received_at", "pk")


def replay_webhook_events(
    *, event_ids=None, unprocessed: bool = False, dry_run: bool = False
) -> list[ReplayedEvent]:
    """Re-run stored webhook events through the live handler path.

    The case this exists for: a delivery that failed on a defect the
    deployment has since fixed. The provider retries for about three days
    and then stops for good, so the stored row is the last copy of an
    event that was never applied — and until it is run again, the local
    state is missing whatever it carried.

    Safety comes from the path, not from this function: the handler is the
    same one live delivery uses (:func:`apply_stored_event`), grants are
    claimed once through ``ProviderGrant``, and the provider-time guard
    records a payload older than the state it would overwrite as
    ``ignored_stale`` instead of applying it. Replaying an event that was
    already processed does nothing at all.

    ``dry_run`` lists what WOULD run and runs no handler. It deliberately
    does not execute-and-roll-back: a handler's reach is not only the
    database, and a rehearsal that sends a letter is not a rehearsal.
    """
    results: list[ReplayedEvent] = []
    for log in replayable_events(event_ids=event_ids, unprocessed=unprocessed):
        result = ReplayedEvent(
            stripe_event_id=log.stripe_event_id,
            event_type=log.event_type,
            received_at=log.received_at,
            previous_error=log.error or "",
        )
        if dry_run:
            result.outcome = (
                EVENT_DUPLICATE if log.processed_at is not None else "pending"
            )
            results.append(result)
            continue
        try:
            result.outcome = apply_stored_event(log)
        except Exception as exc:  # noqa: BLE001 — recorded, then reported
            logger.exception("Replay of Stripe event %s failed", log.stripe_event_id)
            result.outcome = "error"
            result.error = str(exc)
            # The claim's transaction is rolled back; the error is a
            # separate write, exactly as the view records it.
            StripeWebhookEvent.objects.filter(pk=log.pk).update(error=str(exc))
        results.append(result)
    return results


def _is_stale_lifecycle_event(
    sub: Subscription, event: dict, incoming_status=None
) -> bool:
    """Would applying *event* to *sub* move its lifecycle BACKWARDS in time?

    ``None`` on either side means "not comparable, accept": a row that has
    never had a provider time applied (every row before 0.20.0) accepts the
    next event and starts tracking from it, and an event without a
    ``created`` is a payload we cannot order, which is not a reason to drop
    a customer's activation.
    """
    when = provider_event_time(event)
    last = sub.last_provider_event_at
    if when is None or last is None:
        return False
    if when > last:
        return False
    if when < last:
        return True
    # Same second. The more advanced lifecycle status wins; an equal one is
    # applied (re-applying the same state is a no-op, not a regression).
    incoming = _map_stripe_status(incoming_status, None)
    if incoming is None:
        return False
    return LIFECYCLE_RANK.get(incoming, -1) < LIFECYCLE_RANK.get(sub.status, -1)


def _drop_stale(sub: Subscription, event: dict, obj: dict) -> bool:
    """Guard every lifecycle write. True means the caller must do nothing."""
    if not _is_stale_lifecycle_event(sub, event, obj.get("status")):
        return False
    note_stale_event()
    logger.warning(
        "ignoring %s for subscription %s: the provider stamped it %s, older "
        "than the %s already applied to this row (status stays %r). Stripe "
        "does not promise delivery order.",
        event.get("type"),
        obj.get("id"),
        provider_event_time(event),
        sub.last_provider_event_at,
        sub.status,
    )
    return True


def _advance_provider_clock(sub: Subscription, when: Optional[datetime]) -> list[str]:
    """Move the row's provider clock forward (never backwards)."""
    if when is None:
        return []
    if sub.last_provider_event_at is not None and when <= sub.last_provider_event_at:
        return []
    sub.last_provider_event_at = when
    return ["last_provider_event_at"]


def _names_another_subscription(sub: Subscription, subscription_id) -> bool:
    """True when *sub* already names a provider subscription other than this."""
    current = sub.stripe_subscription_id or ""
    return bool(current) and current != str(subscription_id or "")


def _resolve_local_subscription(obj: dict) -> Optional[Subscription]:
    """Find the local row a Stripe subscription object belongs to.

    Three routes, because the row may not yet carry the subscription id
    when the first subscription event arrives:

    1. by ``stripe_subscription_id`` — the steady state;
    2. by ``stripe_customer_id`` — a row created from a checkout that had
       no subscription id yet, adopted here;
    3. by ``metadata.user_id`` — set on ``subscription_data.metadata`` by
       the checkout.

    Routes 2 and 3 return a row only when it names no subscription or this
    one. A row naming another subscription belongs to that one: the events
    of a second subscription of the same user (a duplicate, or one being
    adopted by a checkout that has not landed) must not overwrite or cancel
    it.

    ``None`` means no row is this subscription's yet, and the caller parks
    the period rather than dropping it.
    """
    sub_id = obj.get("id")
    if sub_id:
        sub = Subscription.objects.filter(stripe_subscription_id=sub_id).first()
        if sub is not None:
            return sub
    customer_id = obj.get("customer")
    if customer_id:
        sub = Subscription.objects.filter(
            stripe_customer_id=customer_id
        ).first()
        if sub is not None and _names_another_subscription(sub, sub_id):
            sub = None
        if sub is not None:
            if sub_id and not sub.stripe_subscription_id:
                sub.stripe_subscription_id = str(sub_id)
                sub.save(update_fields=["stripe_subscription_id", "updated_at"])
            return sub
    user_id = (obj.get("metadata") or {}).get("user_id")
    if user_id:
        sub = Subscription.objects.filter(user_id=user_id).first()
        if sub is not None and _names_another_subscription(sub, sub_id):
            sub = None
        if sub is not None:
            changed = []
            if sub_id and not sub.stripe_subscription_id:
                sub.stripe_subscription_id = str(sub_id)
                changed.append("stripe_subscription_id")
            if customer_id and not sub.stripe_customer_id:
                sub.stripe_customer_id = str(customer_id)
                changed.append("stripe_customer_id")
            if changed:
                sub.save(update_fields=[*changed, "updated_at"])
            return sub
    return None


def _stash_subscription_period(
    obj: dict, event: Optional[dict] = None
) -> Optional[PendingSubscriptionPeriod]:
    """Park a period whose local subscription has not been created yet.

    The alternative — what this module did until 0.11.0 — is to return
    silently. That loses the ONLY payload carrying the billing period,
    permanently: the event is marked processed, the checkout that lands a
    moment later grants an undated lot, and the bundle a cancelled
    subscriber keeps is the one nothing can expire.
    """
    sub_id = obj.get("id")
    if not sub_id:
        return None
    when = provider_event_time(event or {})
    existing = PendingSubscriptionPeriod.objects.filter(
        stripe_subscription_id=str(sub_id)
    ).first()
    if (
        existing is not None
        and when is not None
        and existing.provider_event_at is not None
        and when < existing.provider_event_at
    ):
        # Out-of-order delivery reaches the stash too: the checkout has not
        # landed, two subscription events are already parked-and-replaced,
        # and the older one must not be the last word.
        note_stale_event()
        logger.warning(
            "not parking %s for subscription %s: a newer provider event "
            "(%s) is already parked",
            (event or {}).get("type"),
            sub_id,
            existing.provider_event_at,
        )
        return existing
    defaults = {
        "stripe_customer_id": str(obj.get("customer") or ""),
        "status": str(obj.get("status") or ""),
    }
    if when is not None:
        defaults["provider_event_at"] = when
    start, end = _stripe_period(obj)
    if start is not None:
        defaults["current_period_start"] = start
    if end is not None:
        defaults["current_period_end"] = end
    pending, _ = PendingSubscriptionPeriod.objects.update_or_create(
        stripe_subscription_id=str(sub_id), defaults=defaults
    )
    logger.info(
        "parked the billing period of subscription %s — no local row yet "
        "(the checkout has not landed); it is applied when one appears",
        sub_id,
    )
    return pending


def _apply_pending_period(sub: Subscription) -> bool:
    """Apply a parked period to *sub* and drop the stash. True if it changed.

    Also stamps the subscription lots, because the grant this period
    belongs to may already have been written undated.
    """
    if not sub.stripe_subscription_id:
        return False
    pending = PendingSubscriptionPeriod.objects.filter(
        stripe_subscription_id=sub.stripe_subscription_id
    ).first()
    if pending is None:
        return False
    changed: list[str] = []
    if (
        pending.current_period_start is not None
        and pending.current_period_start != sub.current_period_start
    ):
        sub.current_period_start = pending.current_period_start
        changed.append("current_period_start")
    if (
        pending.current_period_end is not None
        and pending.current_period_end != sub.current_period_end
    ):
        sub.current_period_end = pending.current_period_end
        changed.append("current_period_end")
    # The parked status is applied only if the event it came from is newer
    # than what the row has already seen — a period parked before the
    # checkout is normally the newest thing there is, but a reconcile (or a
    # later event) can have moved the row on in the meantime.
    stale_status = (
        pending.provider_event_at is not None
        and sub.last_provider_event_at is not None
        and pending.provider_event_at < sub.last_provider_event_at
    )
    mapped = _map_stripe_status(pending.status, sub.status)
    if not stale_status and mapped is not None and mapped != sub.status:
        sub.status = mapped
        changed.append("status")
    if not stale_status:
        changed.extend(_advance_provider_clock(sub, pending.provider_event_at))
    if changed:
        sub.save(update_fields=[*changed, "updated_at"])
        _stamp_subscription_period(sub)
    pending.delete()
    logger.info(
        "applied the parked billing period of subscription %s to the local "
        "row (changed: %s)",
        sub.stripe_subscription_id,
        ", ".join(changed) or "nothing",
    )
    return bool(changed)


@transaction.atomic
def handle_subscription_updated(event: dict) -> None:
    obj = event["data"]["object"]
    sub = _resolve_local_subscription(obj)
    if not sub:
        if _drop_loser_event(event, obj):
            return
        # Not "nothing to do": this payload carries the billing period, and
        # it is the only one that does. Park it for the checkout that has
        # not landed yet (see _stash_subscription_period).
        _stash_subscription_period(obj, event)
        return
    # `customer.subscription.created` and `.updated` share this handler, so
    # an out-of-order delivery is not a hypothetical: it is how a live
    # `active` was overwritten by an older `incomplete` and a paying
    # customer lost the plan.
    if _drop_stale(sub, event, obj):
        return
    sub.status = _map_stripe_status(obj.get("status"), sub.status)
    fields = [
        "status",
        "updated_at",
        *_apply_stripe_period(sub, obj),
        *_apply_stripe_cancellation(sub, obj),
        *_advance_provider_clock(sub, provider_event_time(event)),
    ]
    sub.save(update_fields=fields)
    _stamp_subscription_period(sub)
    _announce_subscription(sub)


@transaction.atomic
def handle_subscription_deleted(event: dict) -> None:
    obj = event["data"]["object"]
    sub = _resolve_local_subscription(obj)
    if not sub:
        if _drop_loser_event(event, obj):
            return
        _stash_subscription_period(obj, event)
        return
    # A deletion is a lifecycle write like any other: a `.deleted` stamped
    # BEFORE the `.updated` this row already applied is a replay of an old
    # truth, not news.
    if _drop_stale(sub, event, {**obj, "status": "canceled"}):
        return
    from django.utils import timezone

    sub.status = SubscriptionStatus.CANCELLED
    # The provider's own timestamp when it has one: "when did this end" is a
    # question about the subscription, not about when our worker got to it.
    sub.cancelled_at = _epoch_to_datetime(obj.get("canceled_at")) or timezone.now()
    # It HAS ended. A pending cancellation is no longer pending, and a row
    # that says both is a row a UI cannot render.
    sub.cancel_at_period_end = False
    fields = [
        "status",
        "cancelled_at",
        "cancel_at_period_end",
        "updated_at",
        *_apply_stripe_period(sub, obj),
        *_advance_provider_clock(sub, provider_event_time(event)),
    ]
    sub.save(update_fields=fields)
    # The cancellation is the last event that carries a period, so it is the
    # last chance to date a bundle granted before one was known. An undated
    # subscription lot outlives the subscription itself.
    _stamp_subscription_period(sub)
    _announce_subscription(sub)


# ─── Duplicate subscriptions ────────────────────────────────
#
# A user's row names one provider subscription. A second one can still be
# paid for (a session opened before the first one existed, an older pod):
# the customer receives what that session paid for, one of the two stays on
# the row, the other is cancelled after commit and retried until the
# provider confirms, and a review row records it (MODULE.md, "Duplicate
# subscriptions").

#: Outcomes of :func:`measure_subscription`.
MEASURED = "measured"
MISSING = "missing"
UNAVAILABLE = "unavailable"
#: The provider cannot re-read a subscription at all (``fetch_subscription``
#: raises ``NotImplementedError``): no retry will ever measure it.
UNSUPPORTED = "unsupported"

_DEAD_STATUSES = frozenset(
    {SubscriptionStatus.CANCELLED, SubscriptionStatus.INCOMPLETE_EXPIRED}
)
#: A subscription the customer is paying for, and one that is not being
#: paid; the first stays over the second before any price is compared.
_PAID_STATUSES = frozenset({SubscriptionStatus.ACTIVE, SubscriptionStatus.TRIALING})
_UNPAID_STATUSES = frozenset({
    SubscriptionStatus.PAST_DUE,
    SubscriptionStatus.UNPAID,
    SubscriptionStatus.INCOMPLETE,
    SubscriptionStatus.PAUSED,
})


class SubscriptionNotMeasured(RuntimeError):
    """A decision needs a provider measurement that could not be taken.

    Raised by a webhook's ``prepare`` step or handler: the event is left
    unprocessed with this error and the provider redelivers it.
    """


@dataclass(frozen=True)
class SubscriptionMeasurement:
    """One re-read of a provider subscription, for a decision.

    Attributes:
        subscription_id: The provider id that was asked about.
        outcome: :data:`MEASURED`, :data:`MISSING` (the provider has no
            such subscription), :data:`UNAVAILABLE` (the provider could
            not be asked, or answered something unreadable; a retry may
            measure it) or :data:`UNSUPPORTED` (the provider cannot re-read
            subscriptions; no retry will).
        subscription: The provider's subscription object when measured.
        error: Why the measurement is unavailable or unsupported.
    """

    subscription_id: str
    outcome: str
    subscription: Optional[dict] = None
    error: Optional[str] = None

    @property
    def status(self):
        """The local status the measured object maps to, or None."""
        if self.outcome != MEASURED:
            return None
        return _STRIPE_STATUS_MAP.get((self.subscription or {}).get("status"))

    @property
    def is_live(self) -> bool:
        """Measured and not ended. An unknown provider status counts as live."""
        return self.outcome == MEASURED and self.status not in _DEAD_STATUSES

    @property
    def is_renewing(self) -> bool:
        """Live and not set to end at the period end: it will charge again."""
        return self.is_live and (self.subscription or {}).get("cancel_at_period_end") is not True

    @property
    def created(self) -> Optional[datetime]:
        return _epoch_to_datetime((self.subscription or {}).get("created"))


def measure_subscription(subscription_ref) -> SubscriptionMeasurement:
    """Re-read one provider subscription. Never writes; never raises for the provider.

    The provider is never called from inside a database transaction: there
    the answer is :data:`UNAVAILABLE`. A ``missing`` answer changes no row
    by itself; it only means the subscription is no obstacle to a decision.
    """
    ref = str(subscription_ref or "")
    if _inside_a_transaction():
        return SubscriptionMeasurement(
            ref, UNAVAILABLE, error="not measured inside a database transaction"
        )
    return _read_provider_subscription(ref)


def _read_provider_subscription(ref: str, *, bounded: bool = False) -> SubscriptionMeasurement:
    """:func:`measure_subscription` for a caller that runs in a transaction.

    An erasure does: core wraps it in one (``account_closure``). It calls
    this before it locks or writes a row, and *bounded*
    (``PaymentProvider.bounded_calls``).
    """
    try:
        provider = get_provider()
        with provider.bounded_calls() if bounded else contextlib.nullcontext():
            obj = provider.fetch_subscription(ref)
    except NotImplementedError as exc:
        return SubscriptionMeasurement(
            ref, UNSUPPORTED, error=f"{type(exc).__name__}: {exc}"
        )
    except Exception as exc:  # noqa: BLE001 — every other failure is "unavailable"
        error = f"{type(exc).__name__}: {exc}"
        if bounded:  # a closing or erased account: the line names no id
            logger.warning(
                "could not measure the subscription of a closing account — %s",
                type(exc).__name__,
            )
        else:
            logger.warning("could not measure subscription %s — %s", ref, error)
        return SubscriptionMeasurement(ref, UNAVAILABLE, error=error)
    if obj is None:
        return SubscriptionMeasurement(ref, MISSING)
    if not isinstance(obj, dict):
        return SubscriptionMeasurement(
            ref, UNAVAILABLE, error=f"unreadable answer {type(obj).__name__}"
        )
    return SubscriptionMeasurement(ref, MEASURED, subscription=obj)


@dataclass(frozen=True)
class _CheckoutMeasurements:
    session_id: str
    current: SubscriptionMeasurement
    session: SubscriptionMeasurement


#: Set by the checkout's ``prepare`` step, read by the handler that runs
#: next in the same :func:`apply_stored_event` call. Keyed by the session
#: and both subscription ids, so a handler never reads another event's.
_checkout_measurements = contextvars.ContextVar(
    "stapel_billing_checkout_measurements", default=None
)


def _park_measured_period(obj: dict, when: Optional[datetime]) -> None:
    """Park a measured subscription's period, stamped with the event's time.

    Never with "now": the parked status is applied only if it is not older
    than what the row already carries, and the measurement is evidence as of
    the event being prepared. A newer parked event of the same subscription
    is kept.
    """
    sub_id = _provider_id(obj.get("id"))
    if not sub_id:
        return
    with transaction.atomic():
        existing = PendingSubscriptionPeriod.objects.filter(
            stripe_subscription_id=sub_id
        ).first()
        if (
            existing is not None
            and existing.provider_event_at is not None
            and (when is None or existing.provider_event_at > when)
        ):
            return
        start, end = _stripe_period(obj)
        PendingSubscriptionPeriod.objects.update_or_create(
            stripe_subscription_id=sub_id,
            defaults={
                "stripe_customer_id": str(obj.get("customer") or ""),
                "status": str(obj.get("status") or ""),
                "provider_event_at": when,
                "current_period_start": start,
                "current_period_end": end,
            },
        )


def _prepare_checkout_completed(event: dict) -> None:
    """Measure both subscriptions when a plan session would replace another.

    Runs before the handler's transaction. Only when the buyer's row names
    a non-empty subscription id other than the session's: a first purchase
    or a redelivery makes no provider call. An unavailable measurement, or
    a session subscription the provider does not know, raises and the event
    is redelivered: "duplicate" is never decided unmeasured. A provider that
    cannot re-read subscriptions at all (:data:`UNSUPPORTED`) does not
    raise, since no redelivery would measure it: the handler decides from
    the local row (:func:`_second_subscription_decision`).
    """
    _checkout_measurements.set(None)
    obj = (event.get("data") or {}).get("object") or {}
    metadata = obj.get("metadata") or {}
    user_id = metadata.get("user_id")
    package_slug = metadata.get("package")
    if not user_id or get_plan(metadata.get("plan")) is None:
        return
    if package_slug and package_slug in CREDIT_PACKAGES_BY_SLUG:
        return
    session_sub = _provider_id(obj.get("subscription"))
    if not session_sub:
        return
    try:
        current = (
            Subscription.objects.filter(user_id=user_id)
            .values_list("stripe_subscription_id", flat=True)
            .first()
        )
    except (ValueError, ValidationError):
        return
    if not current or current == session_sub:
        return
    measured_current = measure_subscription(current)
    measured_session = measure_subscription(session_sub)
    measurements = _CheckoutMeasurements(
        session_id=str(obj.get("id") or ""),
        current=measured_current,
        session=measured_session,
    )
    if UNSUPPORTED in (measured_current.outcome, measured_session.outcome):
        _checkout_measurements.set(measurements)
        return
    for measured in (measured_current, measured_session):
        if measured.outcome == UNAVAILABLE:
            raise SubscriptionNotMeasured(
                f"subscription {measured.subscription_id} could not be measured "
                f"({measured.error}); checkout {obj.get('id')} is retried"
            )
    if measured_session.outcome == MISSING:
        raise SubscriptionNotMeasured(
            f"the provider does not know subscription {session_sub} of checkout "
            f"{obj.get('id')}; nothing is decided, the event is retried"
        )
    _park_measured_period(measured_session.subscription, provider_event_time(event))
    _checkout_measurements.set(measurements)


def _take_checkout_measurements(
    session_id, current_id: str, session_sub: str
) -> Optional[_CheckoutMeasurements]:
    measured = _checkout_measurements.get()
    _checkout_measurements.set(None)
    if (
        measured is None
        or measured.session_id != str(session_id or "")
        or measured.current.subscription_id != current_id
        or measured.session.subscription_id != session_sub
    ):
        return None
    return measured


@dataclass(frozen=True)
class _Candidate:
    subscription_id: str
    plan: Optional[str]
    created: Optional[datetime]
    #: The measured local status (``SubscriptionStatus``), or None.
    status: Optional[str] = None


def _choose_kept(current: _Candidate, incoming: _Candidate) -> tuple[_Candidate, str]:
    """Which of two renewing subscriptions stays on the row, and by which rule.

    * One is paid (``active``, ``trialing``) and the other is not
      (``past_due``, ``unpaid``, ``incomplete``, ``paused``): the paid one,
      before any other rule — it is what the customer pays for now.
    * Both plans in the catalogue, same currency: the higher ``price_cents``;
      an equal price keeps the newer.
    * Different currencies are not comparable: the newer.
    * A plan the catalogue no longer has loses; both unknown: the newer.

    "Newer" is the provider's ``created``; when it cannot tell them apart,
    *incoming* (the session just paid for) is the newer. The comparison is
    the catalogue price, not what the provider charges (trials, discounts).
    """
    current_plan, incoming_plan = get_plan(current.plan), get_plan(incoming.plan)
    newer = incoming
    if (
        current.created is not None
        and incoming.created is not None
        and current.created > incoming.created
    ):
        newer = current
    if current.status in _PAID_STATUSES and incoming.status in _UNPAID_STATUSES:
        return current, "paid_over_unpaid"
    if incoming.status in _PAID_STATUSES and current.status in _UNPAID_STATUSES:
        return incoming, "paid_over_unpaid"
    if current_plan is None and incoming_plan is None:
        return newer, "both_plans_unknown"
    if current_plan is None:
        return incoming, "unknown_plan_loses"
    if incoming_plan is None:
        return current, "unknown_plan_loses"
    if current_plan.currency.lower() != incoming_plan.currency.lower():
        return newer, "other_currency_newer"
    if current_plan.price_cents != incoming_plan.price_cents:
        winner = current if current_plan.price_cents > incoming_plan.price_cents else incoming
        return winner, "higher_price"
    return newer, "equal_price_newer"


@dataclass(frozen=True)
class _Duplicate:
    kept: str
    loser: str
    kept_plan: Optional[str]
    loser_plan: Optional[str]
    rule: str


def _second_subscription_decision(
    existing: Subscription, obj: dict, plan_slug: str
) -> tuple[str, Optional[_Duplicate], Optional[_CheckoutMeasurements]]:
    """Decide what a paid session for another subscription does to *existing*.

    Returns ``(action, duplicate, measurements)`` with *action* one of
    ``adopt`` (the row's subscription is ended, missing or will not renew),
    ``keep`` (the session's own subscription will not renew: the purchase
    is granted, the row stays) or ``duplicate``.

    A provider that cannot re-read subscriptions (:data:`UNSUPPORTED`)
    leaves only the local row to go by: a row the provider already ended
    (``cancelled``, ``incomplete_expired``) is adopted over with no review;
    any other row is adopted over too, and its subscription is recorded as
    the loser with rule ``unmeasured`` and cancelled, so the session just
    paid for is granted and never cancelled on a guess.
    """
    current_id = existing.stripe_subscription_id
    session_sub = _provider_id(obj.get("subscription")) or ""
    measured = _take_checkout_measurements(obj.get("id"), current_id, session_sub)
    if measured is None:
        raise SubscriptionNotMeasured(
            f"checkout {obj.get('id')} would replace subscription {current_id} "
            f"with {session_sub}, and neither was measured (the handler ran "
            "without its prepare step); nothing is decided"
        )
    current = measured.current
    if UNSUPPORTED in (current.outcome, measured.session.outcome):
        if existing.status in _DEAD_STATUSES:
            return "adopt", None, measured
        return "adopt", _Duplicate(
            kept=session_sub,
            loser=current_id,
            kept_plan=plan_slug,
            loser_plan=existing.plan,
            rule="unmeasured",
        ), measured
    if current.outcome == MISSING or not current.is_renewing:
        return "adopt", None, measured
    if not measured.session.is_renewing:
        logger.warning(
            "checkout %s paid for subscription %s, which will not renew; the "
            "row keeps renewing subscription %s and the purchase is granted",
            obj.get("id"), session_sub, current_id,
        )
        return "keep", None, measured
    kept, rule = _choose_kept(
        _Candidate(current_id, existing.plan, current.created, current.status),
        _Candidate(
            session_sub, plan_slug, measured.session.created, measured.session.status
        ),
    )
    loser = session_sub if kept.subscription_id == current_id else current_id
    loser_plan = plan_slug if loser == session_sub else existing.plan
    return "duplicate", _Duplicate(
        kept=kept.subscription_id,
        loser=loser,
        kept_plan=kept.plan,
        loser_plan=loser_plan,
        rule=rule,
    ), measured


def _take_parked_period_end(
    subscription_id: str, measured: Optional[_CheckoutMeasurements]
) -> Optional[datetime]:
    """The period end parked for a subscription no row will name; drops the park."""
    parked = PendingSubscriptionPeriod.objects.filter(
        stripe_subscription_id=subscription_id
    ).first()
    end = parked.current_period_end if parked is not None else None
    if parked is not None:
        parked.delete()
    if end is None and measured is not None:
        end = _stripe_period(measured.session.subscription or {})[1]
    return end


def _is_recorded_loser(subscription_id) -> bool:
    if not subscription_id:
        return False
    return ProviderGrant.objects.filter(
        provider=ProviderGrant.PROVIDER_LOCAL,
        scope=ProviderGrant.SCOPE_DUPLICATE_SUBSCRIPTION,
        external_id=str(subscription_id),
    ).exists()


def _loser_cancel_confirmed(subscription_id) -> bool:
    return ProviderGrant.objects.filter(
        provider=ProviderGrant.PROVIDER_LOCAL,
        scope=ProviderGrant.SCOPE_DUPLICATE_SUBSCRIPTION_CANCELLED,
        external_id=str(subscription_id),
    ).exists()


def _drop_loser_event(event: dict, obj: dict) -> bool:
    """Acknowledge and drop a lifecycle event of a recorded loser. Not parked.

    After commit the loser is measured again, its cancel confirmed or not:
    a customer who resumes it in the provider's portal makes it renew, and
    that event is the first sign of it.
    """
    sub_id = obj.get("id")
    if not _is_recorded_loser(sub_id):
        return False
    logger.info(
        "ignoring %s for subscription %s: it is a recorded duplicate, and no "
        "row follows it",
        event.get("type"), sub_id,
    )
    loser = str(sub_id)
    transaction.on_commit(
        lambda: _settle_duplicate_subscription(loser, recheck=True), robust=True
    )
    return True


def _record_duplicate(
    *,
    user,
    loser: str,
    kept: Optional[str],
    kept_plan: Optional[str],
    loser_plan: Optional[str],
    rule: str,
    session_id: Optional[str] = None,
    invoice_id: Optional[str] = None,
) -> bool:
    """Write the review row, announce it and schedule the cancel. False if known.

    Must run inside the transaction that grants or books the payment, after
    every write to the subscription row: the announcement leaves with the
    commit, and the cancel is made only after it.
    """
    if not claim_provider_object(
        scope=ProviderGrant.SCOPE_DUPLICATE_SUBSCRIPTION,
        external_id=loser,
        provider=ProviderGrant.PROVIDER_LOCAL,
    ):
        return False
    from .account_links import remember_subscription

    remember_subscription(user.pk, loser)
    logger.warning(
        "duplicate subscription for user %s: %s stays (%s), %s is cancelled "
        "(rule %s)",
        user.id, kept, kept_plan, loser, rule,
    )
    emit(
        "subscription.duplicate_detected",
        {
            "user_id": str(user.id),
            "loser_subscription_id": loser,
            "rule": rule,
            "detected_at": timezone.now().isoformat(),
            **_announce_extras(
                kept_subscription_id=kept,
                kept_plan=kept_plan,
                loser_plan=loser_plan,
                session_id=session_id,
                invoice_id=invoice_id,
            ),
        },
        key=str(user.id),
    )
    transaction.on_commit(lambda: _settle_duplicate_subscription(loser), robust=True)
    return True


#: Outcomes of :func:`_settle_duplicate_subscription`.
SETTLE_CANCELLED = "cancelled"
SETTLE_ENDED = "ended"
SETTLE_CONFIRMED = "already_confirmed"
SETTLE_NOT_RECORDED = "not_recorded"
SETTLE_UNAVAILABLE = "unavailable"
SETTLE_FAILED = "failed"


def _confirm_loser_cancelled(loser: str) -> None:
    with transaction.atomic():
        claim_provider_object(
            scope=ProviderGrant.SCOPE_DUPLICATE_SUBSCRIPTION_CANCELLED,
            external_id=loser,
            provider=ProviderGrant.PROVIDER_LOCAL,
        )


def _reopen_duplicate_review(loser: str) -> None:
    """A confirmed loser renews again: drop its confirmation and resolution."""
    with transaction.atomic():
        ProviderGrant.objects.filter(
            provider=ProviderGrant.PROVIDER_LOCAL,
            scope__in=(
                ProviderGrant.SCOPE_DUPLICATE_SUBSCRIPTION_CANCELLED,
                ProviderGrant.SCOPE_DUPLICATE_SUBSCRIPTION_RESOLVED,
            ),
            external_id=loser,
        ).delete()


def _settle_duplicate_subscription(subscription_id, *, recheck: bool = False) -> str:
    """Stop a recorded duplicate from renewing; record the measured outcome.

    Measures first: a loser already ended, missing at the provider or set
    to end at its period end is confirmed without a second cancel. Otherwise
    ``cancel_subscription`` (cancel at period end) is called, and its
    success is recorded as the ``duplicate_subscription_cancelled`` row. A
    failure is logged and left for the next run of
    :func:`settle_plan_checkouts`. Never called inside a transaction.

    ``recheck`` measures a loser whose cancel is already confirmed (its
    renewal or its own event arrived): measured renewing again — resumed in
    the provider's portal — it is logged at ERROR, its confirmation and any
    resolution are dropped (the review is open again) and it is cancelled
    again. A provider that cannot re-read subscriptions gets the cancel
    without a measurement, once: a confirmed loser is not cancelled again on
    its events, which would answer every cancel's own event with a cancel.
    """
    loser = str(subscription_id or "")
    if not _is_recorded_loser(loser):
        return SETTLE_NOT_RECORDED
    confirmed = _loser_cancel_confirmed(loser)
    if confirmed and not recheck:
        return SETTLE_CONFIRMED
    measured = measure_subscription(loser)
    if measured.outcome == UNAVAILABLE:
        logger.warning(
            "duplicate subscription %s not cancelled yet: %s", loser, measured.error
        )
        return SETTLE_UNAVAILABLE
    if measured.outcome == UNSUPPORTED and confirmed:
        return SETTLE_CONFIRMED
    if measured.outcome == MISSING or (
        measured.outcome == MEASURED and not measured.is_renewing
    ):
        if confirmed:
            return SETTLE_CONFIRMED
        _confirm_loser_cancelled(loser)
        return SETTLE_ENDED
    if confirmed:
        logger.error(
            "duplicate subscription %s renews again although its cancel was "
            "confirmed (resumed at the provider?): its review is reopened and "
            "it is cancelled again",
            loser,
        )
        _reopen_duplicate_review(loser)
    try:
        get_provider().cancel_subscription(loser)
    except Exception as exc:  # noqa: BLE001 — retried by settle_plan_checkouts
        logger.warning(
            "duplicate subscription %s: the cancel failed (%s: %s); it is "
            "retried by settle_plan_checkouts",
            loser, type(exc).__name__, exc,
        )
        return SETTLE_FAILED
    _confirm_loser_cancelled(loser)
    logger.info("duplicate subscription %s will not renew", loser)
    return SETTLE_CANCELLED


def _unsettled_duplicate_subscriptions():
    """Ids of recorded duplicates whose cancel is not confirmed. One query."""
    confirmed = ProviderGrant.objects.filter(
        provider=ProviderGrant.PROVIDER_LOCAL,
        scope=ProviderGrant.SCOPE_DUPLICATE_SUBSCRIPTION_CANCELLED,
    ).values("external_id")
    return (
        ProviderGrant.objects.filter(
            provider=ProviderGrant.PROVIDER_LOCAL,
            scope=ProviderGrant.SCOPE_DUPLICATE_SUBSCRIPTION,
        )
        .exclude(external_id__in=confirmed)
        .order_by("created_at")
        .values_list("external_id", flat=True)
    )


def _settle_duplicate_subscriptions() -> dict[str, int]:
    """Retry the cancel of every recorded duplicate not yet confirmed.

    Run hourly by ``tasks.settle_plan_checkouts``. Returns a count per
    outcome of :func:`_settle_duplicate_subscription`.
    """
    counts: dict[str, int] = {}
    for loser in list(_unsettled_duplicate_subscriptions()):
        outcome = _settle_duplicate_subscription(loser)
        counts[outcome] = counts.get(outcome, 0) + 1
    if counts:
        logger.info("settle_duplicate_subscriptions: %s", counts)
    return counts


def _actor_id(actor) -> str:
    """The id a person's decision is logged under; never an e-mail address."""
    ref = getattr(actor, "pk", actor)
    ref = "" if ref is None else str(ref).strip()
    if not ref:
        raise ValueError("actor is required: name the person who decided")
    if "@" in ref:
        raise ValueError("actor is logged: pass the person's user or id, not an e-mail")
    return ref


def _review_row_for_person(scope: str, loser: str, *, actor, note: str) -> bool:
    actor_id = _actor_id(actor)
    with transaction.atomic():
        created = claim_provider_object(
            scope=scope, external_id=loser, provider=ProviderGrant.PROVIDER_LOCAL
        )
    logger.warning(
        "%s %s by actor %s%s%s",
        scope, loser, actor_id, ": " if note else "", note,
    )
    return created


def record_duplicate_subscription(subscription_id, *, actor, note: str = "") -> bool:
    """Record a provider subscription as a duplicate by hand. False if known.

    For an orphan from before 0.29.1 that a person found (the report): once
    recorded, a refund of its payments opens no debt, its lifecycle events
    are dropped and :func:`settle_plan_checkouts` cancels it. Refused for a
    subscription a row names. No letter is sent; the person tells the
    customer. *actor* is the person's user or user id (logged by id; an
    e-mail address is refused).
    """
    loser = str(subscription_id or "")
    if not loser:
        raise ValueError("a subscription id is required")
    if Subscription.objects.filter(stripe_subscription_id=loser).exists():
        raise ValueError(
            f"subscription {loser} is named by a subscription row; it is not "
            "a duplicate"
        )
    return _review_row_for_person(
        ProviderGrant.SCOPE_DUPLICATE_SUBSCRIPTION, loser, actor=actor, note=note
    )


def resolve_duplicate_subscription(subscription_id, *, actor, note: str = "") -> bool:
    """Close the review of a recorded duplicate. False if already closed.

    Records a person's word (logged with the id of *actor*, a user or user
    id, and *note*); it measures no refund. A duplicate that renews again
    afterwards reopens its review.
    """
    loser = str(subscription_id or "")
    if not _is_recorded_loser(loser):
        raise ValueError(f"subscription {loser} is not a recorded duplicate")
    return _review_row_for_person(
        ProviderGrant.SCOPE_DUPLICATE_SUBSCRIPTION_RESOLVED, loser, actor=actor, note=note
    )


def _continues_beside(kept: Optional[Subscription], loser: str) -> bool:
    """*kept* is a paid subscription that is live now and is not *loser*.

    ``is_paid`` says only that the row names a paid plan and a provider id;
    ``is_active`` (an entitling status and a period not yet over) says the
    plan still continues, which is what the fact and the letter claim.
    """
    return (
        kept is not None
        and kept.is_paid
        and kept.is_active
        and bool(kept.stripe_subscription_id)
        and kept.stripe_subscription_id != loser
    )


def _duplicate_letter_payload(loser: str, recorded_at) -> Optional[dict]:
    """The letter's variables for a duplicate found at a paid checkout, or None.

    Found through the paid session's ledger row, written in the transaction
    that recorded *loser* (no later than *recorded_at*), naming it as its
    own subscription or as ``duplicate_of``. A duplicate found at a renewal
    (booked without a grant) is owed no letter, nor is one a person recorded
    by hand — that person tells the customer — or one whose user is gone.
    """
    row = (
        Transaction.objects.filter(
            Q(metadata__duplicate_of=loser)
            | Q(metadata__stripe_subscription_id=loser, metadata__has_key="duplicate_of"),
            wallet__user__isnull=False,
            created_at__lte=recorded_at,
        )
        .select_related("wallet__user")
        .order_by("created_at", "id")
        .first()
    )
    if row is None:
        return None
    meta = row.metadata or {}
    user = row.wallet.user
    if meta.get("duplicate_of") == loser:
        loser_plan = meta.get("duplicate_of_plan")
    else:
        loser_plan = meta.get("plan")
    kept = Subscription.objects.filter(user=user).first()
    keeps = _continues_beside(kept, loser)
    return {
        "user_id": str(user.pk),
        "loser_subscription_id": loser,
        "kept_subscription_id": kept.stripe_subscription_id if keeps else None,
        "kept_plan": kept.plan if keeps else None,
        "loser_plan": loser_plan,
    }


def _invoice_subscription_user_id(obj: dict) -> Optional[str]:
    """``user_id`` from the subscription metadata an invoice carries, or None."""
    for holder in (
        ((obj.get("parent") or {}).get("subscription_details") or {}),
        (obj.get("subscription_details") or {}),
    ):
        metadata = holder.get("metadata") if isinstance(holder, dict) else None
        if isinstance(metadata, dict) and metadata.get("user_id"):
            return str(metadata["user_id"])
    return None


def _duplicate_owner(subscription_id: str, obj: dict):
    """The user a subscription no row names is attributed to, or None.

    By a ledger row that names the subscription (as its own, or as the
    ``duplicate_of`` of the session that displaced it), else by the
    subscription metadata the invoice carries.
    """
    row = (
        Transaction.objects.filter(
            Q(metadata__stripe_subscription_id=subscription_id)
            | Q(metadata__duplicate_of=subscription_id),
            wallet__user__isnull=False,
        )
        .select_related("wallet__user")
        .order_by("created_at", "id")
        .first()
    )
    if row is not None:
        return row.wallet.user
    user_id = _invoice_subscription_user_id(obj)
    if not user_id:
        return None
    try:
        return _get_user_model().objects.filter(id=user_id).first()
    except (ValueError, ValidationError):
        return None


def _duplicate_plan(subscription_id: str) -> Optional[str]:
    """The plan a subscription's ledger rows were granted for, if any."""
    for meta in (
        Transaction.objects.filter(metadata__stripe_subscription_id=subscription_id)
        .order_by("-created_at", "-id")
        .values_list("metadata", flat=True)
    ):
        plan = (meta or {}).get("plan")
        if plan:
            return str(plan)
    return None


@dataclass(frozen=True)
class _InvoiceMeasurement:
    invoice_id: str
    subscription: SubscriptionMeasurement


#: Set by the invoice's ``prepare`` step for a subscription no row names
#: and no review records; read by the handler of the same event.
_invoice_measurements = contextvars.ContextVar(
    "stapel_billing_invoice_measurements", default=None
)


def _take_invoice_measurement(invoice_id, subscription_id: str):
    measured = _invoice_measurements.get()
    _invoice_measurements.set(None)
    if (
        measured is None
        or measured.invoice_id != str(invoice_id or "")
        or measured.subscription.subscription_id != subscription_id
    ):
        return None
    return measured.subscription


def _book_duplicate_renewal(obj: dict, owner, subscription_id: str) -> None:
    """A paid invoice of a subscription no row names, attributed to *owner*.

    The money is booked (a zero-credit ledger row and ``payment.completed``);
    nothing is granted. A subscription not recorded yet is recorded as a
    duplicate and cancelled after commit only when its ``prepare``
    measured it renewing (or the provider cannot measure it, rule
    ``unmeasured``); an ended, missing or cancel-pending one is a late
    payment of a subscription that was replaced, and only its money is
    booked.
    """
    invoice_id = obj.get("id")
    if not claim_provider_object(scope=ProviderGrant.SCOPE_INVOICE, external_id=invoice_id):
        return
    rule = None
    if not _is_recorded_loser(subscription_id):
        measured = _take_invoice_measurement(invoice_id, subscription_id)
        if measured is None:
            raise SubscriptionNotMeasured(
                f"invoice {invoice_id} of subscription {subscription_id}, which "
                "no row names, was not measured (the handler ran without its "
                "prepare step); nothing is booked"
            )
        if measured.outcome == UNSUPPORTED:
            rule = "unmeasured"
        elif measured.outcome == MEASURED and measured.is_renewing:
            rule = "unattached_renewal"
    plan = _duplicate_plan(subscription_id)
    amount = obj.get("amount_paid")
    currency = (obj.get("currency") or "").lower()
    reason = _invoice_reason(obj)
    duplicate = rule is not None or _is_recorded_loser(subscription_id)
    metadata = {
        "stripe_subscription_id": subscription_id,
        "stripe_invoice_id": invoice_id,
        **({"duplicate_subscription": True} if duplicate else {}),
        **({"plan": plan} if plan else {}),
        **reason,
    }
    paid_by = _recorded_invoice_payments(invoice_id)
    if paid_by:
        metadata[PAID_BY] = paid_by
    txn = _record_payment_without_credits(
        user=owner,
        amount_cents=amount,
        description=(
            f"Duplicate subscription payment: {subscription_id}"
            if duplicate
            else f"Late payment of a replaced subscription: {subscription_id}"
        ),
        metadata=metadata,
    )
    if duplicate:
        logger.error(
            "invoice %s paid for subscription %s, which no row names: booked "
            "for user %s without credits and recorded as a duplicate",
            invoice_id, subscription_id, owner.id,
        )
    else:
        logger.warning(
            "invoice %s paid for subscription %s, which no row names and which "
            "no longer renews: booked for user %s without credits, not a "
            "duplicate",
            invoice_id, subscription_id, owner.id,
        )
    if txn is not None and currency:
        _stamp_recorded_after_commit(invoice_id)
        _announce_payment(
            user=owner,
            txn=txn,
            amount_cents=amount,
            currency=currency,
            **({"plan": plan} if plan else {}),
            **_announce_extras(
                invoice_id=invoice_id,
                invoice_url=_invoice_document_url(obj),
                period_start=_invoice_period_start(obj),
                period_end=_invoice_period_end(obj),
            ),
            **reason,
        )
    if rule is None:
        return
    kept = Subscription.objects.filter(user=owner).first()
    keeps = _continues_beside(kept, subscription_id)
    _record_duplicate(
        user=owner,
        loser=subscription_id,
        kept=kept.stripe_subscription_id if keeps else None,
        kept_plan=kept.plan if keeps else None,
        loser_plan=plan,
        rule=rule,
        invoice_id=invoice_id,
    )


def _prepare_invoice_paid(event: dict) -> None:
    """Before a paid invoice of a subscription no row names is booked.

    A recorded duplicate is measured again, its cancel confirmed or not,
    and cancelled again if it renews (:func:`_settle_duplicate_subscription`,
    ``recheck``). Any other such subscription its user can be found for is
    measured, so the handler can tell a duplicate that renews from a late
    payment of one that was replaced; ``unavailable`` raises and the event
    is redelivered. No transaction is open here.
    """
    _invoice_measurements.set(None)
    obj = (event.get("data") or {}).get("object") or {}
    subscription_id = _invoice_subscription_id(obj)
    if not subscription_id:
        return
    if (obj.get("billing_reason") or "") == "subscription_create":
        return
    if obj.get("status") is not None and obj.get("status") != "paid":
        return
    if Subscription.objects.filter(stripe_subscription_id=subscription_id).exists():
        return
    if _is_recorded_loser(subscription_id):
        _settle_duplicate_subscription(subscription_id, recheck=True)
        return
    invoice_id = _provider_id(obj.get("id"))
    if not invoice_id or ProviderGrant.objects.filter(
        provider="stripe", scope=ProviderGrant.SCOPE_INVOICE, external_id=invoice_id
    ).exists():
        return
    if _duplicate_owner(subscription_id, obj) is None:
        return
    measured = measure_subscription(subscription_id)
    if measured.outcome == UNAVAILABLE:
        raise SubscriptionNotMeasured(
            f"subscription {subscription_id} of invoice {invoice_id} could not be "
            f"measured ({measured.error}); the invoice is retried"
        )
    _invoice_measurements.set(_InvoiceMeasurement(invoice_id, measured))


handle_invoice_paid.prepare = _prepare_invoice_paid
handle_checkout_completed.prepare = _prepare_checkout_completed


# ─── Reconciliation against the provider ───────────────────


#: The fields a reconciliation may repair. Named, not derived, because the
#: report has to be able to say what it changed and a dry run has to be able
#: to say what it WOULD change — from the same list, or the two disagree.
RECONCILED_FIELDS = (
    "status",
    "current_period_start",
    "current_period_end",
    "cancel_at_period_end",
    "cancelled_at",
)


@dataclass
class SubscriptionReconciliation:
    """What re-reading one subscription at the provider found.

    Attributes:
        subscription_id: The local row's primary key.
        stripe_subscription_id: The provider object that was re-read.
        before: ``{field: value}`` as the local row stood.
        after: ``{field: value}`` the provider says it should be.
        changed: The subset of :data:`RECONCILED_FIELDS` that differ.
        applied: Whether the repair was written (False under ``dry_run``).
        missing: The provider has no such subscription any more.
        error: The provider call failed; the row was left untouched.
    """

    subscription_id: str
    stripe_subscription_id: str
    before: dict
    after: dict
    changed: tuple = ()
    applied: bool = False
    missing: bool = False
    error: Optional[str] = None


def _reconcilable_subscriptions(stripe_subscription_ids=None):
    qs = Subscription.objects.exclude(stripe_subscription_id=None).exclude(
        stripe_subscription_id=""
    )
    if stripe_subscription_ids:
        qs = qs.filter(stripe_subscription_id__in=list(stripe_subscription_ids))
    return qs.order_by("created_at", "id")


def reconcile_subscriptions(
    *, dry_run: bool = False, stripe_subscription_ids=None
) -> list[SubscriptionReconciliation]:
    """Re-read every provider-backed subscription and repair what drifted.

    Webhooks are the normal path and this is not a replacement for them:
    it is what closes the window in which they were wrong. A delivery can
    be missed, retried past its window, or — the case this was written for
    — parsed by a reader that did not know where the provider had moved a
    field, in which case every event is received, processed and marked
    green while the local row keeps a value nothing will ever correct.

    The repair reads the provider object through the SAME helpers the
    webhook path uses (:func:`_apply_stripe_period`,
    :func:`_apply_stripe_cancellation`, :func:`_map_stripe_status`), so the
    two cannot disagree about what a payload means.

    Idempotent by construction: a second run finds nothing to change,
    because it compares against the provider rather than accumulating.
    Free-plan rows are not touched — there is no provider object to ask
    about, so "reconciled" would be a claim about nothing.

    Args:
        dry_run: Compute and report, write nothing.
        stripe_subscription_ids: Restrict to these provider ids. Default:
            every row that has one.

    Returns:
        One :class:`SubscriptionReconciliation` per row examined, in
        creation order — including the rows that were already correct, so
        the caller can print a complete before/after ledger.
    """
    provider = get_provider()
    results: list[SubscriptionReconciliation] = []
    for sub in _reconcilable_subscriptions(stripe_subscription_ids):
        before = {field: getattr(sub, field) for field in RECONCILED_FIELDS}
        result = SubscriptionReconciliation(
            subscription_id=str(sub.id),
            stripe_subscription_id=sub.stripe_subscription_id or "",
            before=before,
            after=dict(before),
        )
        try:
            obj = provider.fetch_subscription(sub.stripe_subscription_id)
        except Exception as exc:
            # One unreachable subscription must not abandon the rest: the
            # sweep exists to repair a drifted fleet, and stopping at the
            # first failure leaves every row after it drifted AND unreported.
            result.error = f"{type(exc).__name__}: {exc}"
            logger.warning(
                "reconcile: could not re-read subscription %s — %s",
                sub.stripe_subscription_id,
                result.error,
            )
            results.append(result)
            continue
        if obj is None:
            # Gone at the provider. Cancelling it locally on that basis
            # alone would be guessing at WHY (deleted by an operator? a
            # test-mode id in a live deployment?), so it is reported and
            # left for a human.
            result.missing = True
            logger.warning(
                "reconcile: subscription %s does not exist at the provider "
                "— left untouched",
                sub.stripe_subscription_id,
            )
            results.append(result)
            continue
        sub.status = _map_stripe_status(obj.get("status"), sub.status)
        touched = {
            "status",
            *_apply_stripe_period(sub, obj),
            *_apply_stripe_cancellation(sub, obj),
        }
        result.after = {field: getattr(sub, field) for field in RECONCILED_FIELDS}
        result.changed = tuple(
            field
            for field in RECONCILED_FIELDS
            if field in touched and result.after[field] != before[field]
        )
        if not dry_run:
            # The provider was just asked directly, so the row is current as
            # of NOW in provider time. Stamping that is what stops a stale
            # event — one created before this read and delivered after it —
            # from undoing the repair the moment it lands.
            clock = _advance_provider_clock(sub, timezone.now())
        else:
            clock = []
        if result.changed and not dry_run:
            # ONE transaction for the repair and its announcement. The
            # provider read above is deliberately outside it — a network
            # call must never hold a row open — but everything that follows
            # is the outbox pattern's whole point: the `subscription.changed`
            # row commits iff the repair it describes commits. Emitting it
            # from autocommit announced a repair that a crash one statement
            # later would have left unmade, and stapel-core said so on a
            # client host mid-sweep ("emit('subscription.changed') called
            # outside transaction.atomic()").
            with transaction.atomic():
                sub.save(update_fields=[*result.changed, *clock, "updated_at"])
                # A period that was NULL until now is a bundle nothing could
                # expire. Stamping is the whole point of repairing the dates.
                _stamp_subscription_period(sub)
                _announce_subscription(sub)
            result.applied = True
        elif clock:
            # Nothing drifted, but the read still happened: record that this
            # row was confirmed against the provider at this moment, or a
            # stale event delivered a second later would be free to move it.
            sub.save(update_fields=[*clock, "updated_at"])
        results.append(result)
    return results


# ─── Clawback (refund, dispute, credit note) ────────────────


def _provider_ref_condition(obj: dict) -> Optional[Q]:
    """Rows naming a provider id this refund-shaped object names, or None."""
    lookups = []
    for key, field in (
        ("invoice", "stripe_invoice_id"),
        ("payment_intent", "stripe_payment_intent"),
        ("charge", "stripe_charge_id"),
    ):
        value = obj.get(key)
        if isinstance(value, str) and value:
            lookups.append(Q(**{f"metadata__{field}": value}))
    if not lookups:
        return None
    condition = lookups[0]
    for extra in lookups[1:]:
        condition |= extra
    return condition


def _grant_transactions(obj: dict) -> list[Transaction]:
    """The grant rows a refund-shaped provider object refers to.

    Resolution is by the provider ids the grant recorded on itself:
    the invoice (renewals), the payment intent (one-off packages) and the
    charge. A refund whose object names none of them cannot be matched to a
    grant, and guessing — "the customer's most recent purchase" — would
    claw back credits a different payment bought.
    """
    condition = _provider_ref_condition(obj)
    if condition is None:
        return []
    return list(
        Transaction.objects.filter(condition, credits_delta__gt=0).order_by(
            "created_at", "id"
        )
    )


def _payment_transactions(obj: dict) -> list[Transaction]:
    """The payment rows a refund-shaped object refers to, oldest first.

    Wider than :func:`_grant_transactions`: a payment that bought no credits
    (``credits_delta = 0``) is still the payment being returned, and the
    refund's fact names it, while the clawback has nothing to take from it;
    and a renewal is also found by the charge or payment intent that paid it
    (:data:`PAID_BY`), which the clawback does not read.
    """
    condition = _provider_ref_condition(obj)
    charge = _provider_id(obj.get("charge"))
    if charge is None and obj.get("object") == "charge":
        charge = _provider_id(obj.get("id"))
    for value in (charge, _provider_id(obj.get("payment_intent"))):
        if value:
            extra = Q(**{f"metadata__{PAID_BY}__has_key": value})
            condition = extra if condition is None else condition | extra
    if condition is None:
        return []
    return list(
        Transaction.objects.filter(
            condition,
            credits_delta__gte=0,
            type__in=(TransactionType.CREDIT_PURCHASE, TransactionType.SUBSCRIPTION_BONUS),
        )
        .select_related("wallet")
        .order_by("created_at", "id")
    )


def _clawback_credits(obj: dict, txn: Transaction) -> int:
    """How many of a grant's credits this object takes back.

    A partial refund takes back a proportional part of the bundle: the
    money and the credits were one transaction, so half the money back is
    half the credits back. Anything that does not report both halves of the
    ratio (a dispute, a credit note) is treated as the whole grant — the
    conservative direction for the deployment, and the one a support agent
    can undo with a manual credit.
    """
    granted = txn.credits_delta
    refunded = obj.get("amount_refunded")
    total = obj.get("amount")
    if (
        isinstance(refunded, int)
        and not isinstance(refunded, bool)
        and isinstance(total, int)
        and not isinstance(total, bool)
        and total > 0
        and 0 < refunded < total
    ):
        return max(1, min(granted, round(granted * refunded / total)))
    return granted


@transaction.atomic
def claw_back_grant(
    *,
    txn: Transaction,
    credits: Optional[int] = None,
    description: Optional[str] = None,
    metadata: Optional[dict] = None,
    suppress_debt: bool = False,
    forgiven_reason: str = "",
) -> ClawbackResult:
    """Take back credits a grant handed out, and record what is already gone.

    Only the lots THIS grant created are touched. The alternative — taking
    the shortfall out of whatever else the wallet holds — would pay a
    refunded subscription back with the credits the customer bought for
    cash, which is a second wrong on top of the first.

    Three buckets, and the result names all three: ``reclaimed`` was still
    in the grant's lots; ``forgiven`` had already expired unspent, so the
    deployment took those credits back once already; ``outstanding`` was
    spent, and becomes a :class:`~stapel_billing.models.CreditDebt` the
    next top-up collects.

    ``suppress_debt``: the spent part is forgiven too (``forgiven_spent``
    and ``forgiven_reason`` on the row) and no debt is opened — for money
    this deployment returns because it charged by its own defect.
    """
    now = timezone.now()
    requested = credits if credits is not None else txn.credits_delta
    wallet = Wallet.objects.select_for_update().get(pk=txn.wallet_id)
    _expire_due_lots(wallet, now=now)
    granted_lots = list(
        CreditLot.objects.select_for_update()
        .filter(granting_transaction=txn)
        .order_by("created_at", "id")
    )
    outstanding = requested
    taken: list[tuple[CreditLot, int]] = []
    for lot in granted_lots:
        if outstanding <= 0:
            break
        amount = min(outstanding, lot.credits_remaining)
        if amount <= 0:
            continue
        lot.credits_remaining -= amount
        lot.save(update_fields=["credits_remaining"])
        taken.append((lot, amount))
        outstanding -= amount
    reclaimed = requested - outstanding
    forgiven = 0
    if outstanding > 0 and granted_lots:
        # Credits that died of old age are not credits the customer used.
        # Billing them again would claw back the same credits twice.
        expired = (
            Transaction.objects.filter(
                lot_id__in=[lot.id for lot in granted_lots],
                type=TransactionType.EXPIRATION,
            ).aggregate(total=Sum("credits_delta"))["total"]
            or 0
        )
        forgiven = min(outstanding, -expired)
        outstanding -= forgiven
    forgiven_spent = 0
    if suppress_debt and outstanding > 0:
        forgiven_spent, outstanding = outstanding, 0
        forgiven += forgiven_spent
    balance = _sync_balance(wallet, now=now)
    row_metadata = {
        **_clean_metadata(metadata),
        "clawback_of": str(txn.id),
        "requested": requested,
        "reclaimed": reclaimed,
        "forgiven": forgiven,
        "outstanding": outstanding,
        "lots": _consumption_metadata(taken),
    }
    if suppress_debt:
        row_metadata["forgiven_spent"] = forgiven_spent
        row_metadata["forgiven_reason"] = forgiven_reason or "debt_suppressed"
    row = Transaction.objects.create(
        wallet=wallet,
        lot=_single_lot(taken),
        type=TransactionType.REFUND,
        amount_cents=None,
        credits_delta=-reclaimed,
        balance_after=balance,
        description=description or f"Clawback of {txn.type}",
        metadata=row_metadata,
    )
    debt = None
    if outstanding > 0:
        debt = _open_debt(
            wallet,
            credits=outstanding,
            reason=DebtReason.CLAWBACK,
            type=TransactionType.REFUND,
            description=description or f"Clawback of {txn.type}",
            metadata=row_metadata,
        )
        debt.transaction = row
        debt.save(update_fields=["transaction"])
        row.metadata["debt_id"] = str(debt.id)
        row.save(update_fields=["metadata"])
    logger.info(
        "clawed back %s of %s credit(s) from grant %s (forgiven %s, owed %s)",
        reclaimed,
        requested,
        txn.id,
        forgiven,
        outstanding,
    )
    return ClawbackResult(
        transaction=row,
        requested=requested,
        reclaimed=reclaimed,
        forgiven=forgiven,
        outstanding=outstanding,
        debt=debt,
    )


def _already_clawed_back(txn: Transaction) -> int:
    """Credits earlier clawbacks of *txn* already requested, net of reversals.

    Stripe reports refunds CUMULATIVELY (``amount_refunded`` on the charge),
    so the second partial refund of a charge describes both refunds; the
    clawback for it is the difference, never the whole proportion again.
    """
    total = 0
    for meta in Transaction.objects.filter(
        type=TransactionType.REFUND, metadata__clawback_of=str(txn.id)
    ).values_list("metadata", flat=True):
        try:
            total += int(meta.get("requested") or 0) - int(meta.get("reversed") or 0)
        except (TypeError, ValueError):
            continue
    return max(total, 0)


def _handle_clawback(event: dict, *, label: str) -> None:
    """Shared body of the three money-back webhooks.

    Idempotent per EVENT (``ProviderGrant``, scope ``clawback``): a
    clawback is a spend, and at-least-once delivery must not spend twice.
    The claim is per event rather than per charge on purpose — a partial
    refund and a later second partial refund of the same charge are two
    real clawbacks.
    """
    obj = event.get("data", {}).get("object") or {}
    event_id = event.get("id")
    grants = _grant_transactions(obj)
    if not grants:
        # Not an error and never a guess. On current provider API versions a
        # charge no longer names its invoice, so the refund of a renewal
        # charge cannot be tied to the renewal grant (which recorded only the
        # invoice): the credits stay with the customer, and this line is how
        # a person finds the refund to decide about by hand.
        logger.warning(
            "%s event %s does not name any grant this deployment made "
            "(invoice=%r payment_intent=%r charge=%r) — nothing clawed back, "
            "the credits stay with the customer",
            label,
            event_id,
            obj.get("invoice"),
            obj.get("payment_intent"),
            obj.get("charge"),
        )
        return
    if not claim_provider_object(
        scope=ProviderGrant.SCOPE_CLAWBACK, external_id=event_id
    ):
        return
    for txn in grants:
        _claw_back_remaining(obj, txn, label=label, event_id=event_id)


@transaction.atomic
def _claw_back_remaining(obj: dict, txn: Transaction, *, label: str, event_id) -> None:
    """Claw back what *obj* says is refunded of *txn*, minus earlier clawbacks."""
    # Locked so two refund events for one charge cannot both read the same
    # "already clawed back" total.
    Wallet.objects.select_for_update().filter(pk=txn.wallet_id).first()
    target = min(_clawback_credits(obj, txn), txn.credits_delta)
    credits = target - _already_clawed_back(txn)
    if credits <= 0:
        logger.info(
            "%s event %s: grant %s already clawed back to %s credit(s) — "
            "nothing more to take",
            label,
            event_id,
            txn.id,
            target,
        )
        return
    # Money returned for a subscription recorded as a duplicate was charged
    # by this deployment's own defect: what was spent of it is not a debt.
    suppress = label in _DEBT_FREE_FOR_DUPLICATES and _is_recorded_loser(
        (txn.metadata or {}).get("stripe_subscription_id")
    )
    claw_back_grant(
        txn=txn,
        credits=credits,
        description=f"{label}: {txn.description or txn.type}",
        metadata={
            "clawback_reason": label,
            "stripe_event_id": event_id,
            "stripe_object_id": obj.get("id"),
        },
        suppress_debt=suppress,
        forgiven_reason="duplicate_subscription" if suppress else "",
    )


#: The clawback labels whose debt is suppressed for a recorded duplicate:
#: money this deployment returns (a refund, a credit note) and money the
#: customer's bank takes back (a dispute), which for a duplicate is the
#: customer's answer to being charged twice by this deployment's defect.
_DEBT_FREE_FOR_DUPLICATES = frozenset({"refund", "credit_note", "dispute"})


@transaction.atomic
def handle_charge_refunded(event: dict) -> None:
    """``charge.refunded`` — the money went back, so the credits do too.

    Claws back, then announces ``payment.refunded`` for the money: see
    :func:`_announce_charge_refund`.
    """
    _handle_clawback(event, label="refund")
    _announce_charge_refund(event)


def _inside_a_transaction() -> bool:
    """True when the ledger's database connection is in a transaction.

    Any atomic block but a test case's own wrapper counts, and so does
    autocommit switched off outside any atomic block.
    """
    from django.db import connections, router

    connection = connections[router.db_for_write(Transaction)]
    if any(not getattr(block, "_from_testcase", False) for block in connection.atomic_blocks):
        return True
    return not connection.in_atomic_block and not connection.get_autocommit()


def _attribute_through_provider(obj: dict) -> None:
    """Ask the provider which invoice a refunded or disputed payment paid.

    For a payment no ledger row is tied to by any id — a renewal written
    before :data:`PAID_BY` existed, or one whose ``invoice_payment.paid``
    never arrived or was not subscribed to. The provider's answer is
    stamped onto that invoice's rows like the event would have been
    (:func:`_stamp_paid_by`), so the handler then finds them the ordinary
    way. A failed lookup raises: the webhook is answered with an error and
    redelivered rather than dropped. A provider that cannot be asked is
    logged and the event goes on unattributed.
    """
    if _payment_transactions(obj):
        return
    intent = _provider_id(obj.get("payment_intent"))
    if not intent:
        return
    if _inside_a_transaction():
        logger.warning(
            "cannot tie payment %s to an invoice: the webhook runs inside a "
            "transaction (ATOMIC_REQUESTS?), and the provider is never called "
            "from one", intent,
        )
        return
    try:
        payments = get_provider().fetch_invoice_payments(payment_intent=intent)
    except NotImplementedError as exc:
        logger.warning("cannot tie payment %s to an invoice: %s", intent, exc)
        return
    except ProviderRejected as exc:
        logger.warning(
            "cannot tie payment %s to an invoice: the provider refused the "
            "lookup (HTTP %s)", intent, exc.code,
        )
        return
    charge = _provider_id(obj.get("id")) if obj.get("object") == "charge" else None
    charge = charge or _provider_id(obj.get("charge"))
    with transaction.atomic():
        for entry in payments:
            ref = _invoice_payment_ref(entry)
            if ref is not None and ref[1] == intent:
                stamp = {intent: ref[2], **({charge: ref[2]} if charge else {})}
                _stamp_paid_by(ref[0], stamp)


def _prepare_charge_refunded(event: dict) -> None:
    obj = (event.get("data") or {}).get("object") or {}
    refunded = obj.get("amount_refunded")
    if isinstance(refunded, int) and not isinstance(refunded, bool) and refunded > 0:
        _attribute_through_provider(obj)


#: Run by :func:`apply_stored_event` BEFORE the handler's transaction: the
#: provider call it may make must not hold the event lock or a DB
#: transaction open while it waits on the network.
handle_charge_refunded.prepare = _prepare_charge_refunded


#: Namespace of the ``refund_id`` a credit payment's refund fact carries: a
#: UUID derived from the provider object, so every delivery of one refund
#: computes the same id and a consumer can deduplicate on it.
_REFUND_ID_NAMESPACE = UUID("5f649f71-dfb6-4b7e-ac16-1226124a4b14")


def _refund_payer(rows: list[Transaction]):
    """``(user, plan)`` a refund belongs to, or ``(None, None)``.

    Only money this library took: the payment's own ledger row names the
    wallet that paid. A customer or subscription match alone is not enough
    — the same provider account may sell other things, and their refunds
    are not this library's facts.
    """
    for row in rows:
        if row.wallet.user_id:
            return row.wallet.user, (row.metadata or {}).get("plan")
    return None, None


def _lock_payer_wallet(rows: list[Transaction]) -> None:
    """Lock the wallet the refunded payment went into.

    The module's one lock order: the wallet row first, then anything under
    it; the clawback beside a refund fact takes the same wallet. The wallet
    exists because the payment's row does, so nothing is created here.
    """
    Wallet.objects.select_for_update().filter(pk=rows[0].wallet_id).first()


def _row_invoice_id(rows: list[Transaction]) -> Optional[str]:
    for row in rows:
        invoice_id = (row.metadata or {}).get("stripe_invoice_id")
        if invoice_id:
            return invoice_id
    return None


def _remember_charge(rows: list[Transaction], *, charge_id, payment_intent) -> None:
    """Record a payment's charge id beside its payment intent in ``paid_by``.

    A refund names both; a later dispute of the same payment may name only
    the charge, and there is no provider lookup by charge to fall back on.
    Called under the paying wallet's lock; each row is re-read under lock.
    """
    if not charge_id or not payment_intent:
        return
    for row in rows:
        known = (row.metadata or {}).get(PAID_BY) or {}
        if payment_intent not in known or charge_id in known:
            continue
        locked = Transaction.objects.select_for_update().get(pk=row.pk)
        current = dict((locked.metadata or {}).get(PAID_BY) or {})
        current[charge_id] = current.get(payment_intent, 0)
        locked.metadata = {**(locked.metadata or {}), PAID_BY: current}
        locked.save(update_fields=["metadata"])


def _refund_watermark(charge_id: str) -> int:
    """The cumulative refunded amount already announced for a charge."""
    prefix = f"{charge_id}:"
    seen = 0
    for external_id in ProviderGrant.objects.filter(
        provider="stripe",
        scope=ProviderGrant.SCOPE_REFUND_FACT,
        external_id__startswith=prefix,
    ).values_list("external_id", flat=True):
        try:
            seen = max(seen, int(external_id[len(prefix):]))
        except ValueError:
            continue
    return seen


def _newest_refund(obj: dict, amount: int) -> dict:
    """The charge's newest listed refund, when it is the one being announced.

    Current provider API versions do not list refunds on a charge, so this
    is usually empty; when the list is there and its newest refund is
    exactly the amount announced, its id, reason and time ride on the fact.
    """
    listed = [
        r for r in ((obj.get("refunds") or {}).get("data") or [])
        if isinstance(r, dict) and r.get("status", "succeeded") == "succeeded"
    ]
    if not listed:
        return {}
    newest = max(listed, key=lambda r: r.get("created") or 0)
    return newest if newest.get("amount") == amount else {}


def _refund_moment(*candidates) -> str:
    for ts in candidates:
        moment = _epoch_to_datetime(ts)
        if moment is not None:
            return moment.isoformat()
    return timezone.now().isoformat()


def _announce_refund(
    *, user, plan, rows: list[Transaction], key: str, amount: int, currency, created_at,
    kind: str, full, **extra,
) -> None:
    """Emit ``payment.refunded`` for money a credit or plan payment returned.

    Inside the webhook's atomic block, through the outbox, like
    ``payment.completed``. ``refund_amount_minor`` is THIS refund and
    ``refund_id`` is stable per provider refund. No ``amount_cents``: in the
    reference shape of this fact it is the payment total, and one field must
    not mean two things; the payment's total is ``payment_amount_cents``.
    """
    row = rows[0] if rows else None
    meta = (row.metadata or {}) if row is not None else {}
    emit(
        "payment.refunded",
        {
            "user_id": str(user.id),
            "refund_amount_minor": int(amount),
            "currency": (currency or "").lower(),
            "created_at": created_at,
            "refund_id": str(uuid5(_REFUND_ID_NAMESPACE, f"stripe:{key}")),
            "refund_kind": kind,
            "provider": "stripe",
            "simulated": bool(meta.get("simulated")),
            **({"full": bool(full)} if full is not None else {}),
            **_announce_extras(
                transaction_id=str(row.id) if row is not None else None,
                package=meta.get("package"),
                plan=meta.get("plan") or plan,
                **extra,
            ),
        },
        key=str(user.id),
    )


def _announce_charge_refund(event: dict) -> None:
    """``payment.refunded`` once per provider refund of a charge.

    The charge reports refunds CUMULATIVELY (``amount_refunded``), and on
    current API versions lists none of them, so the unit announced is the
    step in that total: each delivery claims ``<charge>:<cumulative>`` and
    announces the difference from the highest total already announced, under
    the paying wallet's lock. A redelivery finds its claim and stays silent;
    two partial refunds are two facts for their own amounts; a refund whose
    event arrives after a later one is already inside the later fact, so the
    money is never counted twice. Announced whether or not a ledger row or a
    clawback exists — the money went back either way.
    """
    obj = event.get("data", {}).get("object") or {}
    charge_id = _provider_id(obj.get("id"))
    refunded = obj.get("amount_refunded")
    if not isinstance(refunded, int) or isinstance(refunded, bool) or refunded <= 0:
        logger.info(
            "charge.refunded for %s carries no refunded amount (%r) — nothing "
            "to announce", charge_id, refunded,
        )
        return
    if not charge_id:
        logger.error(
            "charge.refunded event %s names no charge — cannot announce a "
            "refund it cannot deduplicate", event.get("id"),
        )
        return
    rows = _payment_transactions(obj)
    user, plan = _refund_payer(rows)
    if user is None:
        logger.warning(
            "charge.refunded for %s (event %s): cannot attribute the refund to "
            "a local account — payment.refunded NOT emitted",
            charge_id, event.get("id"),
        )
        return
    _lock_payer_wallet(rows)
    _remember_charge(
        rows, charge_id=charge_id, payment_intent=_provider_id(obj.get("payment_intent"))
    )
    amount = refunded - _refund_watermark(charge_id)
    if amount <= 0:
        logger.info(
            "charge.refunded for %s at %s: already announced up to that total",
            charge_id, refunded,
        )
        return
    if not claim_provider_object(
        scope=ProviderGrant.SCOPE_REFUND_FACT, external_id=f"{charge_id}:{refunded}"
    ):
        return
    total = obj.get("amount")
    listed = _newest_refund(obj, amount)
    _announce_refund(
        user=user,
        plan=plan,
        rows=rows,
        key=f"refund:{charge_id}:{refunded}",
        amount=amount,
        currency=obj.get("currency"),
        created_at=_refund_moment(listed.get("created"), event.get("created")),
        kind="refund",
        full=obj.get("refunded") is True
        or (isinstance(total, int) and not isinstance(total, bool) and refunded >= total),
        refunded_minor=refunded,
        payment_amount_cents=total if isinstance(total, int) else None,
        charge_id=charge_id,
        payment_intent_id=_provider_id(obj.get("payment_intent")),
        invoice_id=_provider_id(obj.get("invoice")) or _row_invoice_id(rows),
        provider_refund_id=listed.get("id"),
        reason=listed.get("reason"),
    )


def _announce_dispute_lost(event: dict) -> None:
    """``payment.refunded`` (``refund_kind = "dispute"``) when a dispute is lost.

    Announced when the dispute CLOSES lost, not when it opens: only then is
    the money definitively gone, and a dispute that is won returns nothing,
    so no fact ever has to be taken back. The credits were already clawed
    back when it opened (:func:`handle_dispute_created`).
    """
    obj = event.get("data", {}).get("object") or {}
    dispute_id = _provider_id(obj.get("id"))
    amount = obj.get("amount")
    if not dispute_id or not isinstance(amount, int) or isinstance(amount, bool) or amount <= 0:
        logger.info("lost dispute %s carries no usable amount — nothing announced", dispute_id)
        return
    rows = _payment_transactions(obj)
    user, plan = _refund_payer(rows)
    if user is None:
        logger.warning(
            "lost dispute %s (event %s): cannot attribute it to a local "
            "account — payment.refunded NOT emitted", dispute_id, event.get("id"),
        )
        return
    _lock_payer_wallet(rows)
    _remember_charge(
        rows,
        charge_id=_provider_id(obj.get("charge")),
        payment_intent=_provider_id(obj.get("payment_intent")),
    )
    if not claim_provider_object(
        scope=ProviderGrant.SCOPE_REFUND_FACT, external_id=f"dispute:{dispute_id}"
    ):
        return
    paid = rows[0].amount_cents if rows else None
    _announce_refund(
        user=user,
        plan=plan,
        rows=rows,
        key=f"dispute:{dispute_id}",
        amount=amount,
        currency=obj.get("currency"),
        created_at=_refund_moment(event.get("created"), obj.get("created")),
        kind="dispute",
        full=(amount >= paid) if isinstance(paid, int) and paid > 0 else None,
        payment_amount_cents=paid,
        dispute_id=dispute_id,
        charge_id=_provider_id(obj.get("charge")),
        payment_intent_id=_provider_id(obj.get("payment_intent")),
        invoice_id=_row_invoice_id(rows),
        reason=obj.get("reason"),
    )


def _prepare_dispute_closed(event: dict) -> None:
    obj = (event.get("data") or {}).get("object") or {}
    if obj.get("status") == "lost":
        _attribute_through_provider(obj)


def handle_dispute_created(event: dict) -> None:
    """``charge.dispute.created`` — the customer's bank took the money back.

    Clawed back at the moment the dispute opens rather than when it is
    resolved: the credits are spendable now, and a dispute that is later
    won is one manual credit, while a dispute lost after the credits were
    spent is unrecoverable.
    """
    _handle_clawback(event, label="dispute")


@transaction.atomic
def handle_dispute_closed(event: dict) -> None:
    """``charge.dispute.closed`` — a WON dispute gives the credits back.

    The clawback ran when the dispute opened. When the merchant wins, the
    money stays, so the credits the dispute took come back: what was taken
    out of the grant's lots is re-credited with the grant's expiry, and the
    debt it opened is closed (what that debt already collected is credited
    back too). A LOST dispute takes no credits (they were clawed back when
    it opened) and announces the money as ``payment.refunded``
    (:func:`_announce_dispute_lost`). Any other outcome changes nothing.
    Idempotent per event and per clawback row.
    """
    obj = event.get("data", {}).get("object") or {}
    event_id = event.get("id")
    status = obj.get("status")
    dispute_id = obj.get("id")
    if status == "lost":
        _announce_dispute_lost(event)
        return
    if status != "won" or not dispute_id:
        logger.info(
            "dispute %s closed with status %r — nothing to give back", dispute_id, status
        )
        return
    rows = list(
        Transaction.objects.filter(
            type=TransactionType.REFUND,
            metadata__clawback_reason="dispute",
            metadata__stripe_object_id=dispute_id,
        ).order_by("created_at", "id")
    )
    if not rows:
        logger.warning(
            "won dispute %s (event %s) matches no clawback of ours", dispute_id, event_id
        )
        return
    if not claim_provider_object(
        scope=ProviderGrant.SCOPE_CLAWBACK, external_id=event_id
    ):
        return
    for row in rows:
        _reverse_clawback(row, event_id=event_id)


handle_dispute_closed.prepare = _prepare_dispute_closed


@transaction.atomic
def _reverse_clawback(row: Transaction, *, event_id) -> int:
    """Undo one clawback row. Returns the credits given back."""
    now = timezone.now()
    wallet = Wallet.objects.select_for_update().get(pk=row.wallet_id)
    row = Transaction.objects.select_for_update().get(pk=row.pk)
    meta = dict(row.metadata or {})
    if meta.get("reversed"):
        return 0
    grant = Transaction.objects.filter(pk=meta.get("clawback_of")).first()
    reclaimed = int(meta.get("reclaimed") or 0)
    collected = 0
    debt_id = meta.get("debt_id")
    if debt_id:
        debt = CreditDebt.objects.select_for_update().filter(pk=debt_id).first()
        if debt is not None:
            collected = max(debt.credits_initial - debt.credits_outstanding, 0)
            if debt.credits_outstanding > 0:
                debt.credits_outstanding = 0
                debt.settled_at = now
                debt.metadata = {**(debt.metadata or {}), "cancelled_by": event_id}
                debt.save(update_fields=["credits_outstanding", "settled_at", "metadata"])
    given_back = reclaimed + collected
    if given_back > 0:
        template = (
            CreditLot.objects.filter(granting_transaction=grant)
            .order_by("created_at", "id")
            .first()
            if grant is not None
            else None
        )
        lot = CreditLot.objects.create(
            wallet=wallet,
            source=template.source if template else LotSource.ADJUSTMENT,
            credits_initial=given_back,
            credits_remaining=given_back,
            expires_at=template.expires_at if template else None,
            granting_transaction=grant,
        )
        _expire_due_lots(wallet, now=now)
        balance = _sync_balance(wallet, now=now)
        Transaction.objects.create(
            wallet=wallet,
            lot=lot,
            type=TransactionType.ADJUSTMENT,
            amount_cents=None,
            credits_delta=given_back,
            balance_after=balance,
            description="Dispute won: credits restored",
            metadata={
                "dispute_won": True,
                "reverses": str(row.id),
                "stripe_event_id": event_id,
            },
        )
    meta["reversed"] = int(meta.get("requested") or 0)
    meta["reversed_by"] = event_id
    row.metadata = meta
    row.save(update_fields=["metadata"])
    if given_back > 0:
        _settle_debts(wallet, now=now)
    logger.info(
        "dispute won: restored %s credit(s) from clawback %s", given_back, row.id
    )
    return given_back


def handle_credit_note_created(event: dict) -> None:
    """``credit_note.created`` — an invoice was credited back, in part or whole."""
    _handle_clawback(event, label="credit_note")


# ─── Money that did not arrive ─────────────────────────────


def _failed_payment_user(obj: dict):
    """The local user behind a failed charge, or None.

    Two routes, in order of how much they prove. The invoice names its
    subscription, and the subscription row names its owner — that is an
    identification, not a guess. Falling back to the Stripe customer id is
    weaker but still a fact this module stored itself when the subscription
    was opened.

    None is a real answer and the caller must respect it: a failure this
    deployment cannot attribute to an account is a failure it must not
    write to anybody, and a notice sent to the wrong payer about a card
    that is not theirs is worse than the silence.
    """
    subscription_id = _invoice_subscription_id(obj)
    if subscription_id:
        sub = Subscription.objects.filter(
            stripe_subscription_id=subscription_id
        ).select_related("user").first()
        if sub:
            return sub.user, sub.plan
    customer_id = obj.get("customer")
    if isinstance(customer_id, dict):
        customer_id = customer_id.get("id")
    if customer_id:
        sub = Subscription.objects.filter(
            stripe_customer_id=customer_id
        ).select_related("user").first()
        if sub:
            return sub.user, sub.plan
    return None, None


def _decline_reason(obj: dict) -> str:
    """The most human thing Stripe said about why it failed.

    Preference order is deliberate: the message written for a person beats
    the code written for a machine, and the code beats nothing. The
    notification layer turns a bare code into a sentence and drops codes it
    does not recognise, so passing one along is safe.
    """
    error = obj.get("last_payment_error") or obj.get("outcome") or {}
    for source in (error, obj):
        if not isinstance(source, dict):
            continue
        for key in ("seller_message", "message"):
            value = source.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    for source in (error, obj):
        if not isinstance(source, dict):
            continue
        for key in ("decline_code", "code", "failure_code", "network_status"):
            value = source.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return ""


def _announce_payment_failed(*, user, amount_cents, currency, **extra) -> None:
    """Emit ``payment.failed`` — the fact that had no event at all.

    A new fact rather than a flag on ``payment.completed``: "money arrived"
    and "money did not arrive" are opposite facts, and a consumer that
    subscribed to the first and got the second (recordings' un-parking
    handler, for one) would resume work nobody paid for.

    Through the outbox like its sibling, so the notice leaves iff the
    webhook transaction commits.
    """
    from django.utils import timezone

    emit(
        "payment.failed",
        {
            "user_id": str(user.id),
            "amount_cents": int(amount_cents or 0),
            "currency": (currency or "").lower(),
            # When the attempt failed. Required, and for the same reason
            # payment.completed carries created_at: the subscriber refuses to
            # write to a human about money without being able to tell how long
            # ago it happened (notifications.staleness_refusal). The provider
            # payload has no single reliable field for this across invoice and
            # charge objects, so it is stamped here, at the moment the webhook
            # is reconciled — which is within seconds of the attempt.
            "created_at": timezone.now().isoformat(),
            **extra,
        },
        key=str(user.id),
    )


@transaction.atomic
def handle_invoice_payment_failed(event: dict) -> None:
    """``invoice.payment_failed`` — a renewal was declined.

    Grants nothing and claws nothing back: the ledger is already correct,
    because a renewal that was not paid for never granted anything. The only
    thing missing was somebody telling the subscriber, which is what the
    emitted fact is for.

    Deliberately NOT idempotency-claimed here. Stripe retries a failed
    invoice on its own schedule and fires this event each time, and each of
    those is a true, separate fact about a distinct attempt. Collapsing the
    retries into one letter is the NOTIFICATION's job and is keyed on the
    invoice there — a fact is not the right place to hide a send-once rule.
    """
    obj = event["data"]["object"]
    user, plan = _failed_payment_user(obj)
    if not user:
        logger.warning(
            "invoice.payment_failed for invoice %s: no local subscription "
            "names its owner — nobody to notify",
            obj.get("id"),
        )
        return
    amount = obj.get("amount_due")
    if not isinstance(amount, int):
        amount = obj.get("amount_remaining")
    _announce_payment_failed(
        user=user,
        amount_cents=amount,
        currency=obj.get("currency") or "",
        **_announce_extras(
            invoice_id=obj.get("id"),
            plan=plan,
            decline_reason=_decline_reason(obj),
            invoice_url=_invoice_document_url(obj),
            final_attempt=True if _is_final_attempt(obj) else None,
        ),
    )


def _is_final_attempt(obj: dict) -> bool:
    """True when the provider will not retry this invoice by itself.

    Stripe sets ``next_payment_attempt`` to null once its retry schedule is
    spent. Only a key that is PRESENT and null counts: a payload that does
    not carry the field says nothing, and telling a customer "we will not
    try again" when we will is worse than the ordinary notice. Invoices sent
    for manual payment never have an automatic attempt, and the first
    invoice of a subscription is paid while the customer is at checkout, so
    neither of those is a "last attempt".
    """
    if "next_payment_attempt" not in obj or obj["next_payment_attempt"] is not None:
        return False
    if (obj.get("collection_method") or "charge_automatically") != "charge_automatically":
        return False
    return (obj.get("billing_reason") or "") != "subscription_create"


@transaction.atomic
def handle_charge_failed(event: dict) -> None:
    """``charge.failed`` — a card was declined outside the invoice flow.

    The one-off purchase half of the same silence. Weaker than its invoice
    sibling by nature: a bare charge carries no subscription, so the payer
    is found through the stored Stripe customer id or not at all, and a
    charge this deployment cannot attribute is dropped with a log line
    rather than mailed at a guess.
    """
    obj = event["data"]["object"]
    if _provider_id(obj.get("invoice")):
        # The invoice's own failure event tells this payer, keyed on the
        # invoice; a second letter keyed on the charge would be a duplicate.
        # Current API versions no longer put the invoice on a charge, which
        # is why hosts with subscriptions should not subscribe to
        # charge.failed at all (MODULE.md).
        return
    user, plan = _failed_payment_user(obj)
    if not user:
        logger.warning(
            "charge.failed for charge %s: cannot attribute it to a local "
            "account — nobody to notify",
            obj.get("id"),
        )
        return
    _announce_payment_failed(
        user=user,
        amount_cents=obj.get("amount"),
        currency=obj.get("currency") or "",
        **_announce_extras(
            payment_intent_id=obj.get("payment_intent") or obj.get("id"),
            plan=plan,
            decline_reason=_decline_reason(obj),
        ),
    )


# ─── Comp periods (subscription time given, not sold) ───────
#
# "Put them back on Pro for a month, on us" used to be done by editing
# `Subscription.current_period_end`, which is a MIRROR of the provider's
# period: the next subscription webhook re-reads it from Stripe and the
# comp disappears without a trace. A comp period is its own row instead,
# it names who gave it and why, and nothing the provider says can erase
# it. No Stripe write happens here at all — this is local entitlement.


@dataclass
class CompPeriodPreview:
    """What :func:`extend_subscription` did, or would do under a dry run.

    Attributes:
        subscription_id: The local row the comp belongs to.
        plan: The plan the window entitles to.
        starts_at / ends_at: The window.
        days: Its length as asked for.
        reason / granted_by: The audit half.
        applied: False under a dry run (the default).
        stacked_on: The live comp period this one was appended to, if any.
        comp_period_id: The row written, when it was written.
        upgrade_from: The plan the provider is charging for, when this comp
            ranks above it — the window then opens immediately and governs
            while it is open. None for a same-or-lower comp.
        bundle_*: The credit difference, when ``grant_bundle`` was asked
            for. ``bundle_credits`` is what would actually be granted (0
            when there is nothing to add, or a comp bundle is still live —
            ``bundle_note`` then says which), between
            ``bundle_baseline_credits`` on ``bundle_baseline_plan`` and
            ``bundle_plan_credits`` on this comp's plan, expiring at
            ``bundle_expires_at``.
    """

    subscription_id: str
    plan: str
    starts_at: datetime
    ends_at: datetime
    days: int
    reason: str
    granted_by: str = ""
    applied: bool = False
    stacked_on: Optional[str] = None
    comp_period_id: Optional[str] = None
    upgrade_from: Optional[str] = None
    bundle_credits: Optional[int] = None
    bundle_plan_credits: Optional[int] = None
    bundle_baseline_plan: Optional[str] = None
    bundle_baseline_credits: Optional[int] = None
    bundle_expires_at: Optional[datetime] = None
    bundle_note: Optional[str] = None
    bundle_transaction_id: Optional[str] = None


def live_comp_period(subscription_id, now=None):
    """The open comp window for a subscription row, or None."""
    from .models import CompPeriod

    now = now or timezone.now()
    return (
        CompPeriod.objects.filter(
            subscription_id=subscription_id,
            revoked_at=None,
            starts_at__lte=now,
            ends_at__gt=now,
        )
        .order_by("-ends_at")
        .first()
    )


def latest_comp_period(subscription_id, now=None):
    """The comp window that runs longest into the future, open or pending."""
    from .models import CompPeriod

    now = now or timezone.now()
    return (
        CompPeriod.objects.filter(
            subscription_id=subscription_id, revoked_at=None, ends_at__gt=now
        )
        .order_by("-ends_at")
        .first()
    )


def governing_comp_period(subscription_id, now=None):
    """The open comp window that entitles to the MOST, or None.

    Windows can overlap — an upgrade comp starts immediately while an
    earlier window still runs, and stacking is explicitly allowed — so
    "the open one" is not a single row. The one that governs is the one
    on the highest-ranked plan (``catalog.plan_rank``); between two
    windows on the same plan, the one that runs longest.

    Picking by end date alone, which is what a single ``ORDER BY
    -ends_at`` did, would hand back the LOWER plan whenever somebody had
    a long cheap window and a short expensive one.
    """
    from .models import CompPeriod

    now = now or timezone.now()
    comps = CompPeriod.objects.filter(
        subscription_id=subscription_id,
        revoked_at=None,
        starts_at__lte=now,
        ends_at__gt=now,
    )
    best = None
    best_key = None
    for comp in comps:
        rank = plan_rank(comp.plan)
        key = (-1 if rank is None else rank, comp.ends_at)
        if best_key is None or key > best_key:
            best, best_key = comp, key
    return best


def comp_plan_for_user(user_id, now=None) -> Optional[str]:
    """The plan a live comp window entitles this user to, or None.

    Read by :mod:`stapel_billing.entitlements`. Deliberately keyed on the
    user rather than the subscription, because that is the question the
    entitlement surface asks.
    """
    sub = Subscription.objects.filter(user_id=user_id).only("id").first()
    if sub is None:
        return None
    comp = governing_comp_period(sub.id, now=now)
    return comp.plan if comp is not None else None


def effective_plan(user_id, now=None) -> str:
    """The plan that governs this user RIGHT NOW — the answer, in one place.

    Two things can entitle: the provider's subscription (while its status
    is one that entitles) and an open comp window. Since 0.21.0 the one
    that governs is simply **the higher-ranked of the two**, where rank is
    position on the host's configured ladder (``catalog.plan_rank``):

    * comp ABOVE the paid plan — an upgrade the operator granted without
      touching the provider (no plan change, no proration, no charge) —
      governs while the window is open, and the account falls back to the
      paid plan the moment it closes, with no action;
    * comp at or BELOW the paid plan keeps its original meaning: it does
      nothing while the subscription entitles, and carries the account
      afterwards;
    * no entitling subscription — lapsed, cancelled, or simply the default
      plan — and the comp governs, which is what comp time was built for.

    The ``Subscription.plan`` column is NOT touched by any of this: it
    mirrors the provider, so a webhook rewriting it must not be able to
    erase a comp, and ``billing_reconcile_subscriptions`` must not read the
    comped plan as drift. The effective plan is computed, never stored.
    """
    sub = (
        Subscription.objects.filter(user_id=user_id)
        .only("id", "plan", "status")
        .first()
    )
    default = Subscription._meta.get_field("plan").get_default()
    if sub is None:
        return default
    candidates = []
    if sub.status in _GRANTING_SUBSCRIPTION_STATUSES and sub.plan:
        candidates.append(sub.plan)
    comp_slug = comp_plan_for_user(user_id, now=now)
    if comp_slug:
        candidates.append(comp_slug)
    if not candidates:
        return default
    # An unranked slug (a plan the host retired but rows still carry) sorts
    # below every configured one rather than winning by accident.
    return max(candidates, key=lambda slug: (plan_rank(slug) is not None, plan_rank(slug) or 0))


#: Where a comp window may be told to open. ``None`` means "decide from
#: the grant": an upgrade opens now, anything else opens when the paid
#: period (or the window it stacks on) closes.
COMP_STARTS_NOW = "now"
COMP_STARTS_PERIOD_END = "period_end"


def _comp_bundle_is_live(user_id, now) -> bool:
    """Is a comp credit bundle from an earlier window still unspent-by-time?

    The guard behind "a re-run or a stack must not double-grant". Per-row
    idempotency (the key on the transaction) only stops the SAME comp
    period granting twice; a stacked window is a new row and would grant
    again on top of credits the customer still has.
    """
    from .models import Transaction

    if user_id is None:
        return False
    return Transaction.objects.filter(
        wallet__user_id=user_id,
        metadata__comped=True,
        lot__expires_at__gt=now,
    ).exists()


def extend_subscription(
    *,
    subscription: Subscription,
    days: Optional[int] = None,
    reason: str,
    actor: str = "",
    plan: Optional[str] = None,
    until=None,
    starts: Optional[str] = None,
    stack: bool = False,
    grant_bundle: bool = False,
    apply: bool = False,
    now=None,
) -> CompPeriodPreview:
    """Give this subscription comp time. Dry run unless ``apply``.

    Two shapes, and the difference is whether the plan is a step UP from
    what the provider is charging for:

    * **Carry** (the original): comp on the same plan, or a lower one.
      The window opens when the paid-for one closes, so comp days are
      added to the customer's service rather than spent underneath a
      period they already paid for.
    * **Upgrade** (0.21.0): comp on a HIGHER-ranked plan than the live
      subscription. It opens immediately — "put her on pro until the end
      of her current period" is worth nothing if it starts when that
      period ends — governs while it is open
      (:func:`effective_plan`), and lapses back to the paid plan by
      itself. Nothing is sent to the provider: no plan change, no
      proration, no charge, and ``Subscription.plan`` is not touched.

    Length is ``days=`` or ``until=``, exactly one. ``until`` is the
    moment the window closes, which is what "until the end of her current
    period" actually means (the command spells it
    ``--until-period-end``).

    With ``grant_bundle=True`` the customer also gets the DIFFERENCE in
    bundled credits between the comp plan and the plan they are on, as a
    lot that expires with the window. It is flagged ``comped`` in the
    ledger so :func:`real_money` and revenue reports leave it out, and it
    is granted at most once while such a lot is still live.

    Refuses to stack silently: if a comp window is already open or
    pending, ``stack=True`` is required — two people each granting "a
    month" without knowing about the other is exactly how an account ends
    up comped forever.

    Args:
        subscription: The local row to extend.
        days: How many days of comp time. Positive. Exclusive with *until*.
        reason: Why. Required — this is the audit.
        actor: Who granted it (admin username, or the shell user).
        plan: The plan to entitle to. Defaults to the subscription's own
            plan, which must not be the default one.
        until: When the window closes (aware datetime). Exclusive with *days*.
        starts: ``"now"`` or ``"period_end"`` to override the choice the
            upgrade/carry distinction otherwise makes.
        stack: Append to an existing window instead of refusing.
        grant_bundle: Also grant the credit difference (see above).
        apply: Write. The default computes and writes nothing.
        now: Test seam.

    Raises:
        ValueError: on a non-positive length, both or neither of
            days/until, an empty reason, a plan that resolves to the
            default one, an unknown plan, a window that ends before it
            starts, or an unrequested stack.
    """
    from django.db import transaction as db_transaction

    from .models import CompPeriod, LotSource, TransactionType

    now = now or timezone.now()
    if (days is None) == (until is None):
        raise ValueError(
            "pass exactly one of days= or until= — a window needs a length "
            "or an end, and two of them is an ambiguity, not a longer grant"
        )
    if days is not None:
        days = int(days)
        if days <= 0:
            raise ValueError(
                "days must be positive — a comp period of nothing is not a grant"
            )
    if starts not in (None, COMP_STARTS_NOW, COMP_STARTS_PERIOD_END):
        raise ValueError(
            f"starts must be {COMP_STARTS_NOW!r}, {COMP_STARTS_PERIOD_END!r} "
            f"or None, not {starts!r}"
        )
    reason = (reason or "").strip()
    if not reason:
        raise ValueError("a reason is required: an unexplained comp is the row an audit stops on")

    slug = plan or subscription.plan
    default_plan = Subscription._meta.get_field("plan").get_default()
    if slug == default_plan:
        raise ValueError(
            f"this subscription is on the default plan ({default_plan!r}), so "
            f"comping it would entitle to nothing new — name the plan "
            f"explicitly (plan=...) if that is what you mean"
        )
    entry = get_plan(slug)
    if entry is None:
        # The catalogue, never the shipped enum: a host sells its own
        # plans and its subscriptions carry its own slugs, so the enum
        # check this replaced refused to comp any real customer of a
        # deployment whose ladder is not ours.
        configured = ", ".join(plan_slugs()) or "(none)"
        raise ValueError(
            f"unknown plan {slug!r} — STAPEL_BILLING['PLANS'] configures: "
            f"{configured}"
        )

    # What the provider is entitling this account to right now, which is
    # both the thing an upgrade is measured against and the baseline for
    # the credit difference.
    entitling = subscription.status in _GRANTING_SUBSCRIPTION_STATUSES
    baseline_slug = subscription.plan if entitling else default_plan
    comp_rank = plan_rank(slug)
    baseline_rank = plan_rank(baseline_slug)
    is_upgrade = (
        entitling
        and comp_rank is not None
        and (baseline_rank is None or comp_rank > baseline_rank)
    )

    existing = latest_comp_period(subscription.id, now=now)
    if existing is not None and not stack:
        raise ValueError(
            f"subscription {subscription.id} already has comp time until "
            f"{existing.ends_at.isoformat()} ({existing.reason!r}, granted by "
            f"{existing.granted_by or 'unknown'}). Pass stack=True to add to "
            f"it — comp time must never grow by accident."
        )

    if starts == COMP_STARTS_NOW or (starts is None and is_upgrade):
        # An upgrade is what somebody is waiting for. Even when it stacks,
        # it opens now: the higher plan governs while both windows are
        # open, and the lower one is still there underneath afterwards.
        starts_at = now
    elif existing is not None:
        starts_at = existing.ends_at
    else:
        # Start where the paid period ends, so the gift is not consumed by
        # service the customer has already paid for.
        period_end = subscription.current_period_end
        starts_at = period_end if period_end and period_end > now else now

    if until is not None:
        ends_at = until
        if timezone.is_naive(ends_at):
            ends_at = timezone.make_aware(ends_at)
        if ends_at <= starts_at:
            raise ValueError(
                f"until={ends_at.isoformat()} is not after the window opens "
                f"({starts_at.isoformat()}) — that is a window of nothing. "
                f"For an already-lapsed period, name a later moment."
            )
        days = (ends_at - starts_at).days
    else:
        ends_at = starts_at + timedelta(days=days)

    preview = CompPeriodPreview(
        subscription_id=str(subscription.id),
        plan=slug,
        starts_at=starts_at,
        ends_at=ends_at,
        days=days,
        reason=reason,
        granted_by=actor or "",
        stacked_on=str(existing.id) if existing is not None else None,
        upgrade_from=baseline_slug if is_upgrade else None,
    )

    if grant_bundle:
        baseline_entry = get_plan(baseline_slug)
        preview.bundle_baseline_plan = baseline_slug
        preview.bundle_baseline_credits = (
            baseline_entry.monthly_credits_included if baseline_entry else 0
        )
        preview.bundle_plan_credits = entry.monthly_credits_included
        difference = preview.bundle_plan_credits - preview.bundle_baseline_credits
        preview.bundle_credits = max(difference, 0)
        preview.bundle_expires_at = ends_at
        if subscription.user_id is None:
            preview.bundle_credits = 0
            preview.bundle_note = (
                "the subscription's owner has been erased — there is no "
                "wallet to grant into"
            )
        elif difference <= 0:
            preview.bundle_note = (
                f"{slug} bundles {preview.bundle_plan_credits} credit(s) and "
                f"{baseline_slug} already bundles "
                f"{preview.bundle_baseline_credits} — nothing to add"
            )
        elif _comp_bundle_is_live(subscription.user_id, now):
            preview.bundle_credits = 0
            preview.bundle_note = (
                "a comp bundle granted earlier has not expired yet — not "
                "granting a second one (credits do not stack by accident "
                "any more than windows do)"
            )

    if not apply:
        return preview

    with db_transaction.atomic():
        comp = CompPeriod.objects.create(
            subscription=subscription,
            plan=slug,
            starts_at=starts_at,
            ends_at=ends_at,
            reason=reason,
            granted_by=actor or "",
        )
        preview.applied = True
        preview.comp_period_id = str(comp.id)

        if grant_bundle and preview.bundle_credits:
            txn = credit(
                user=subscription.user,
                credits=preview.bundle_credits,
                type=TransactionType.SUBSCRIPTION_BONUS,
                source=LotSource.SUBSCRIPTION,
                description=(
                    f"Comp bundle: {slug} minus {baseline_slug} "
                    f"({preview.bundle_credits} credits) — {reason}"
                ),
                expires_at=ends_at,
                # Per comp period, so a retried command cannot grant twice
                # for the same window; the live-lot guard above is what
                # stops a DIFFERENT window granting on top of it.
                idempotency_key=f"comp-bundle:{comp.id}",
                metadata={
                    # No money arrived for these credits. The flag is read
                    # by real_money() — a revenue report that counts comped
                    # credits as sales is a report that overstates the
                    # month, and metadata is the only place a consumer of
                    # the ledger can see it.
                    "comped": True,
                    "comp_period_id": str(comp.id),
                    "comp_reason": reason,
                    "comp_plan": slug,
                    "comp_baseline_plan": baseline_slug,
                },
            )
            preview.bundle_transaction_id = str(txn.id)

        # Inside the atomic block (0.20.2): the fact and the row it
        # describes commit together, so no consumer can be told about a
        # comp that rolled back. Consumers cache entitlements, and this is
        # what tells them to drop that cache — the plan on the payload is
        # the EFFECTIVE one, which is the comp plan while the window is
        # open and the provider's again once it closes.
        if subscription.user_id is not None:
            _announce_comp(subscription, comp, now=now)

    logger.info(
        "comp period %s: subscription %s on %s from %s to %s (%s) granted by "
        "%s%s",
        comp.id,
        subscription.id,
        slug,
        starts_at,
        ends_at,
        reason,
        actor or "unknown",
        f", +{preview.bundle_credits} credits" if preview.bundle_credits else "",
    )
    return preview


def _announce_comp(sub: Subscription, comp, now=None) -> None:
    """Emit ``subscription.changed`` for a comp window that was just written.

    The payload's ``plan`` is the effective plan, because that is the one
    a consumer gates on; ``current_period_end`` stays the PROVIDER's, and
    the window's own end travels as ``comped_until`` so a consumer can
    tell "paid until" from "comped until" rather than inferring either.
    """
    emit(
        "subscription.changed",
        {
            "user_id": str(sub.user_id),
            "plan": effective_plan(sub.user_id, now=now),
            "status": sub.status,
            "current_period_end": sub.current_period_end.isoformat()
            if sub.current_period_end
            else None,
            "cancel_at_period_end": bool(sub.cancel_at_period_end),
            "comped_until": comp.ends_at.isoformat(),
        },
        key=str(sub.user_id),
    )
    subscription_changed.send(sender=Subscription, subscription=sub)
