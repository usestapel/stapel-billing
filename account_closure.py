"""An account that closes or is erased stops being charged.

Three moments. A closure is about the user's row (``Subscription`` is one per
user), an erasure about every subscription known to be theirs
(``account_links``):

* ``user.deletion_initiated``: the provider subscription is stopped the way
  ``CLOSURE_SUBSCRIPTION_CANCEL`` says (default: at the period end).
* ``user.deletion_cancelled``: a renewal this module turned off is turned on
  again. One the customer had turned off before the closure stays off.
* erasure (``gdpr.erase_subject``): the subscription is ended the way
  ``ERASURE_SUBSCRIPTION_CANCEL`` says (default: immediately) and the open
  checkout sessions are expired, BEFORE the provider ids are blanked. Without a confirmed answer
  :class:`SubscriptionCancelPending` is raised: no receipt, nothing blanked,
  asked again on redelivery.

Every decision is taken on a fresh read of the provider's subscription, so a
repeat after a lost answer sends no second call. The provider may be called
inside a database transaction here (core runs an owner's erasure in one, and
the outbox relay every handler): it is called before this module locks or
writes a row, and through ``PaymentProvider.bounded_calls``.
"""
from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

from django.db import DatabaseError, connections, router, transaction
from django.db.models import Q
from django.utils import timezone

from .conf import CANCEL_AT_PERIOD_END, subscription_cancel_timing
from .models import ErasureRelease, ProviderGrant, Subscription, SubscriptionStatus

logger = logging.getLogger(__name__)


class SubscriptionCancelPending(RuntimeError):
    """The provider has not confirmed; the work is not done and is retried.

    A ``RuntimeError``: core treats ``TypeError``, ``ValueError`` and
    ``ValidationError`` from an owner as an unusable key and does not ask
    again. The message names the local row only, never a provider id.
    """


#: How :func:`_stop` left the provider subscription.
ENDED = "ended"
ENDING = "ending"


def _pending(row_pk, what: str, why: str) -> SubscriptionCancelPending:
    message = f"row {row_pk}: {what} is not confirmed ({why})"
    logger.error("%s; it is retried", message)
    return SubscriptionCancelPending(message)


def _name(exc: BaseException) -> str:
    """The kind of a failure. Its text and traceback may hold provider ids."""
    status = getattr(exc, "http_status", None)
    return type(exc).__name__ + (f", HTTP {status}" if isinstance(status, int) else "")


@dataclass(frozen=True)
class RowlessSubscription:
    """A provider subscription of the account that no row names.

    ``pk`` is that of the record that links it (``account_links``).
    """

    pk: object
    stripe_subscription_id: str = field(repr=False)
    stripe_customer_id: Optional[str] = field(repr=False)
    cancel_at_period_end: bool = False


# ─── "The provider does not know it" ───────────────────────


def _known_customer(customer_id: Optional[str]) -> bool:
    """Does this key's account know the customer? Raises without an answer."""
    from .services import get_provider

    if not customer_id:
        return False
    provider = get_provider()
    try:
        with provider.bounded_calls():
            return provider.customer_exists(customer_id) is True
    except NotImplementedError:
        return False


def _release_of(row_pk, ref: str):
    from .erased_subjects import object_digest

    releases = ErasureRelease.objects.filter(
        row_id=row_pk, action=ErasureRelease.ACTION_RELEASE
    )
    if not releases.exists():
        return None
    return releases.filter(object_digest=object_digest(ref)).first()


def _require_release(row_pk, ref: str, what: str, why: str) -> None:
    """Pass a row only on an operator's recorded release; raise without one."""
    release = _release_of(row_pk, ref)
    if release is None:
        raise _pending(
            row_pk, what, f"{why}; see manage.py billing_release_erasure {row_pk}"
        )
    logger.warning("row %s: released by an operator (%s)", row_pk, release.pk)


def _confirm_missing(row_pk, ref: str, customer_id: Optional[str], what: str) -> None:
    """Accept "no such object" only from the account that knows the customer.

    A key of another account gives the same answer. Raises unless the customer
    can be read (a deleted one too) or an operator released the row.
    """
    try:
        known = _known_customer(customer_id)
    except Exception as exc:  # noqa: BLE001 — any failure means "not confirmed"
        raise _pending(row_pk, what, f"the customer: {_name(exc)}") from None
    if not known:
        _require_release(
            row_pk, ref, what,
            "the provider knows neither the object nor its customer, as with a key "
            "of another account",
        )


def _measure(sub: Subscription, what: str):
    """Read the provider's subscription, or raise when it did not answer."""
    from .services import MISSING, UNAVAILABLE, _read_provider_subscription

    measured = _read_provider_subscription(sub.stripe_subscription_id, bounded=True)
    if measured.outcome == UNAVAILABLE:
        raise _pending(sub.pk, what, "the provider could not be read")
    if measured.outcome == MISSING:
        _confirm_missing(sub.pk, sub.stripe_subscription_id, sub.stripe_customer_id, what)
    return measured


def _stop(
    sub, setting: str, *, before_period_end=None, at_period_end: Optional[bool] = None
) -> tuple:
    """Stop *sub* at the provider: ``(state, cancel sent, measurement)``.

    *setting* names the timing; *at_period_end* overrides it.
    """
    from .services import MEASURED, MISSING, get_provider

    what = "the provider cancel"
    measured = _measure(sub, what)
    if measured.outcome == MISSING:
        logger.warning(
            "subscription row %s: the provider has no such subscription; "
            "nothing to cancel", sub.pk,
        )
        return ENDED, False, measured
    if measured.outcome == MEASURED and not measured.is_live:
        return ENDED, False, measured

    if at_period_end is None:
        at_period_end = subscription_cancel_timing(setting) == CANCEL_AT_PERIOD_END
    if at_period_end:
        if measured.outcome == MEASURED and not measured.is_renewing:
            return ENDING, False, measured
        # Unread, the row's own word is no confirmation: the cancel is sent
        # again. It still tells whose decision the end of the renewal was.
        renewing = measured.outcome == MEASURED or not sub.cancel_at_period_end
        if renewing and before_period_end:
            before_period_end()
    try:
        provider = get_provider()
        with provider.bounded_calls():
            if at_period_end:
                provider.cancel_subscription(sub.stripe_subscription_id)
            else:
                provider.cancel_subscription_now(sub.stripe_subscription_id)
    except NotImplementedError:
        if measured.outcome != MEASURED:
            _require_release(
                sub.pk, sub.stripe_subscription_id, what,
                "the payment provider can neither read a subscription nor end it "
                f"at once: implement cancel_subscription_now or set {setting}="
                f"'{CANCEL_AT_PERIOD_END}'",
            )
            return ENDED, False, measured
        raise _pending(
            sub.pk, what,
            "the payment provider has no immediate cancel: implement "
            f"cancel_subscription_now or set {setting}='{CANCEL_AT_PERIOD_END}'",
        ) from None
    except Exception as exc:  # noqa: BLE001 — any failure means "not confirmed"
        raise _pending(sub.pk, what, _name(exc)) from None
    return (ENDING if at_period_end else ENDED), True, measured


def _stopped_fields(sub: Subscription, state: str) -> dict:
    """What the local row says once the provider confirmed *state*."""
    fields = {"cancelled_at": sub.cancelled_at or timezone.now()}
    if state == ENDED:
        return {**fields, "status": SubscriptionStatus.CANCELLED,
                "cancel_at_period_end": False}
    return {**fields, "cancel_at_period_end": True}


def _write(sub: Subscription, fields: dict) -> None:
    for name, value in fields.items():
        setattr(sub, name, value)
    sub.save(update_fields=[*fields, "updated_at"])


def _provider_subscription_of(user_id) -> Optional[Subscription]:
    sub = Subscription.objects.filter(user_id=user_id).first()
    return sub if sub is not None and sub.stripe_subscription_id else None


# ─── Records ───────────────────────────────────────────────
#
# ProviderGrant rows under PROVIDER_LOCAL; all leave with the erasure. Written
# in the caller's transaction, except what another worker or a retry has to see
# at once (_apart): the moment a closure was cancelled, and the one row that says
# whether a closure turned a renewal off. Two workers may handle a closure and
# its cancellation side by side: one commits the confirmation and then looks for
# the moment, the other commits the moment and then looks for the row.


def _records(scope: str):
    return ProviderGrant.objects.filter(provider=ProviderGrant.PROVIDER_LOCAL, scope=scope)


_RENEWAL_SCOPES = (
    ProviderGrant.SCOPE_CLOSURE_RENEWAL_INTENT, ProviderGrant.SCOPE_CLOSURE_RENEWAL_OFF,
)


def _renewal_rows(sub: Subscription, *scopes):
    return ProviderGrant.objects.filter(
        provider=ProviderGrant.PROVIDER_LOCAL, scope__in=scopes or _RENEWAL_SCOPES,
        external_id__startswith=f"{sub.stripe_subscription_id}:",
    )


def _renewal_ref(sub: Subscription, started_ms: Optional[int]) -> str:
    """The row belongs to one closure of one subscription."""
    return f"{sub.stripe_subscription_id}:{started_ms or 0}"


def _shares_the_transaction() -> bool:
    """SQLite has one writer: a second connection would wait for the first."""
    return connections[router.db_for_write(ProviderGrant)].vendor == "sqlite"


def _apart(sub: Subscription, work):
    """Run *work* in a transaction of its own, committed when this returns.

    On a second connection when the caller is inside a transaction (the outbox
    relay holds one around every handler). SQLite, and a test case that rolls
    itself back, use the caller's.
    """
    connection = connections[router.db_for_write(ProviderGrant)]

    def run():
        with transaction.atomic(using=connection.alias):
            return work()

    def run_and_close():
        own = connections[connection.alias]
        try:
            with transaction.atomic(using=own.alias):
                if own.vendor == "postgresql":
                    with own.cursor() as cursor:
                        cursor.execute("SET LOCAL lock_timeout = '5s'")
                return work()
        finally:
            own.close()

    blocks = connection.atomic_blocks
    inline = not blocks or _shares_the_transaction() or getattr(
        blocks[0], "_from_testcase", False
    )
    try:
        if inline:
            return run()
        with ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(run_and_close).result()
    except DatabaseError as exc:
        raise _pending(sub.pk, "the closure's own record", _name(exc)) from None


def _hold_off_an_erasure(sub: Subscription, user_id) -> None:
    """For :func:`_apart`: nothing may be written behind an erasure's back."""
    from .account_links import lock_accounts

    lock_accounts([user_id, f"subscription:{sub.pk}"], exclusive=False)
    if Subscription.objects.filter(pk=sub.pk, user__isnull=True).exists():
        raise _pending(sub.pk, "the closure", "its account was erased meanwhile")


def _intend(sub: Subscription, user_id, started_ms: Optional[int]) -> None:
    """Before the provider is asked. Rows of an earlier closure go: it renews now."""
    def work():
        _hold_off_an_erasure(sub, user_id)
        _renewal_rows(sub).delete()
        ProviderGrant.objects.create(
            provider=ProviderGrant.PROVIDER_LOCAL,
            scope=ProviderGrant.SCOPE_CLOSURE_RENEWAL_INTENT,
            external_id=_renewal_ref(sub, started_ms),
        )

    _apart(sub, work)


def _confirm(sub: Subscription, started_ms: Optional[int]) -> bool:
    """The provider answered. False: the intent is gone, and nothing is written."""
    rows = ProviderGrant.objects.filter(
        provider=ProviderGrant.PROVIDER_LOCAL, external_id=_renewal_ref(sub, started_ms)
    )
    off = ProviderGrant.SCOPE_CLOSURE_RENEWAL_OFF
    return _apart(sub, lambda: bool(
        rows.filter(scope=ProviderGrant.SCOPE_CLOSURE_RENEWAL_INTENT).update(scope=off)
    ) or rows.filter(scope=off).exists())


def _found_off(sub: Subscription, user_id, started_ms: Optional[int]) -> bool:
    """A closure finds the renewal off. Did this one turn it off?

    A row of another closure says nothing about this one: it becomes an intent,
    which nothing is resumed on.
    """
    own = _renewal_ref(sub, started_ms)

    def work():
        rows = dict(_renewal_rows(sub).values_list("external_id", "scope"))
        if rows and own not in rows:
            _hold_off_an_erasure(sub, user_id)
            _renewal_rows(sub).delete()
            ProviderGrant.objects.create(
                provider=ProviderGrant.PROVIDER_LOCAL,
                scope=ProviderGrant.SCOPE_CLOSURE_RENEWAL_INTENT, external_id=own,
            )
        return rows.get(own) == ProviderGrant.SCOPE_CLOSURE_RENEWAL_OFF

    return _apart(sub, work)


def _turned_off_by_us(
    sub: Subscription, user_id, at_ms: int, *, first: bool
) -> Optional[bool]:
    """Did the closure cancelled at *at_ms* turn the renewal off? None: not known.

    A confirmation counts for the first cancellation after its closure started.
    A cancellation (*first*) stamped before the closure on record is not known
    to be of that closure: two clocks may disagree.
    """
    def work():
        rows = [
            (scope, _started(ref))
            for scope, ref in _renewal_rows(sub).values_list("scope", "external_id")
        ]
        return rows, _cancellation_moments(user_id)

    known, moments = _apart(sub, work)
    rows = [row for row in known if row[1] <= at_ms]
    if not rows:
        return None if known and first else False
    return True if any(
        scope == ProviderGrant.SCOPE_CLOSURE_RENEWAL_OFF
        and not any(started <= ms < at_ms for ms in moments)
        for scope, started in rows
    ) else None


def _started(ref: str) -> int:
    return int(ref.rsplit(":", 1)[1])


def _forget_renewal(sub: Subscription, at_ms: Optional[int]) -> None:
    """The closures that started until *at_ms* are over; None: all of them."""
    def forget():
        over = [
            pk for pk, ref in _renewal_rows(sub).values_list("pk", "external_id")
            if at_ms is None or _started(ref) <= at_ms
        ]
        ProviderGrant.objects.filter(pk__in=over).delete()

    _apart(sub, forget)


def customer_cancelled(sub: Subscription) -> None:
    """The customer cancelled *sub* themselves, and the provider confirmed it.

    Whatever a closure did before, the end of the renewal is now the customer's
    decision: no cancelled closure turns it on again. An answer the closure
    still waits for confirms nothing afterwards (:func:`_confirm`). Raises
    :class:`SubscriptionCancelPending` when the records cannot be cleared.
    """
    _forget_renewal(sub, None)


def _record(scope: str, external_id: str) -> None:
    from .services import claim_provider_object

    with transaction.atomic():
        claim_provider_object(
            scope=scope, external_id=external_id, provider=ProviderGrant.PROVIDER_LOCAL
        )


def _cancellations(user_id):
    return _records(ProviderGrant.SCOPE_CLOSURE_CANCELLED).filter(
        external_id__startswith=f"{user_id}:"
    )


def _cancellation_moments(user_id) -> list:
    return [
        int(ref.rsplit(":", 1)[1])
        for ref in _cancellations(user_id).values_list("external_id", flat=True)
    ]


def _cancelled_at(sub: Subscription, user_id, started_ms: Optional[int]) -> Optional[int]:
    """When the closure started at *started_ms* was cancelled, if it was."""
    if started_ms is None:
        return None
    moments = _apart(sub, lambda: _cancellation_moments(user_id))
    return min((ms for ms in moments if ms >= started_ms), default=None)


def _note(scope: str, user_id) -> None:
    from .erased_subjects import account_digest

    _record(scope, account_digest(user_id))


def _forget_notes(user_id, *scopes) -> None:
    from .erased_subjects import account_digest

    notes = ProviderGrant.objects.filter(
        provider=ProviderGrant.PROVIDER_LOCAL, scope__in=scopes
    )
    if notes.exists():
        notes.filter(external_id=account_digest(user_id)).delete()


def note_waiting(user_id) -> None:
    """The erasure of this account was requested and is not done yet.

    Links what belongs to it, too: its user may be deleted while it waits, and
    ``billing_release_erasure`` needs a row for each subscription.
    """
    from . import account_links
    from .erased_subjects import _account

    user_id = _account(user_id)
    _note(ProviderGrant.SCOPE_ERASURE_WAITING, user_id)
    account_links.remember_rows(user_id)
    for ref in account_links.subscriptions(user_id)[1]:
        account_links.remember_subscription(user_id, ref)


def forget_waiting(user_id) -> None:
    """The erasure is done."""
    _forget_notes(
        user_id, ProviderGrant.SCOPE_ERASURE_WAITING, ProviderGrant.SCOPE_CLOSURE_OPEN
    )


# ─── Closure ───────────────────────────────────────────────


def _tell_unknown(sub: Subscription) -> None:
    logger.error(
        "subscription row %s: its account closure was cancelled and it still ends at "
        "its period end; whether the closure or the customer turned the renewal off "
        "is not known. Ask the customer, and resume it at the provider if they want it",
        sub.pk,
    )


def closure_started(user_id, started_ms: Optional[int] = None) -> None:
    """Stop the user's subscription for a closure. Idempotent; raises to be retried.

    *started_ms* is the event's own time: a delivery retried after the
    closure was cancelled only undoes what an earlier one left.
    """
    from .erased_subjects import _account

    user_id = _account(user_id)
    sub = _provider_subscription_of(user_id)
    if sub is None:
        return
    cancelled_ms = _cancelled_at(sub, user_id, started_ms)
    if cancelled_ms is not None:
        _undo(sub, user_id, cancelled_ms)
        _forget_renewal(sub, cancelled_ms)
        return
    _note(ProviderGrant.SCOPE_CLOSURE_OPEN, user_id)
    asked = []

    def before_period_end():
        _intend(sub, user_id, started_ms)
        asked.append(True)

    state, sent, _measured = _stop(
        sub, "CLOSURE_SUBSCRIPTION_CANCEL", before_period_end=before_period_end
    )
    ours = state == ENDING and (
        _confirm(sub, started_ms) if asked else _found_off(sub, user_id, started_ms)
    )
    if sent or (ours and not sub.cancel_at_period_end):
        fields = {**_stopped_fields(sub, state), "updated_at": timezone.now()}
        if not Subscription.objects.filter(
            pk=sub.pk, stripe_subscription_id=sub.stripe_subscription_id
        ).update(**fields):
            # Erased while the provider was being asked.
            _forget_notes(user_id, ProviderGrant.SCOPE_CLOSURE_OPEN)
            return
        logger.info("subscription row %s: %s after an account closure", sub.pk, state)
    if ours:
        cancelled_ms = _cancelled_at(sub, user_id, started_ms)
        if cancelled_ms is not None:
            # Cancelled while the provider was being asked.
            _resume(sub, cancelled_ms)


def _undo(sub: Subscription, user_id, at_ms: int, *, first: bool = False) -> None:
    """Turn the renewal on again if the closure cancelled at *at_ms* turned it off.

    Only its own confirmed cancel is undone; an unconfirmed one goes to a
    person. *first*: this is the cancellation itself, not a late closure event.
    """
    from .services import MEASURED, MISSING

    ours = _turned_off_by_us(sub, user_id, at_ms, first=first)
    if ours:
        _resume(sub, at_ms)
        return
    if ours is False and not (first and _shares_the_transaction()):
        logger.info("subscription row %s: the closure turned no renewal off", sub.pk)
        return
    measured = _measure(sub, "the provider resume")
    if measured.outcome == MISSING or (
        measured.outcome == MEASURED and (not measured.is_live or measured.is_renewing)
    ):
        # The row stays: the delivery that asks may still run. It looks for the
        # moment after its confirmation.
        return
    if ours is None or measured.outcome == MEASURED or sub.cancel_at_period_end:
        _tell_unknown(sub)
        _forget_renewal(sub, None if first else at_ms)


def closure_cancelled(user_id, cancelled_at: datetime) -> None:
    """Undo what :func:`closure_started` did. Idempotent; raises to be retried."""
    from .erased_subjects import _account

    user_id = _account(user_id)
    _forget_notes(user_id, ProviderGrant.SCOPE_CLOSURE_OPEN)
    sub = _provider_subscription_of(user_id)
    if sub is None:
        return
    at_ms = int(cancelled_at.timestamp() * 1000)

    def write_the_moment():
        _hold_off_an_erasure(sub, user_id)
        ProviderGrant.objects.get_or_create(
            provider=ProviderGrant.PROVIDER_LOCAL,
            scope=ProviderGrant.SCOPE_CLOSURE_CANCELLED, external_id=f"{user_id}:{at_ms}",
        )

    _apart(sub, write_the_moment)
    _undo(sub, user_id, at_ms, first=True)


def _resume(sub: Subscription, at_ms: int) -> None:
    from .services import MEASURED, MISSING, get_provider

    what = "the provider resume"
    measured = _measure(sub, what)
    if measured.outcome == MISSING or (
        measured.outcome == MEASURED and not measured.is_live
    ):
        logger.warning(
            "subscription row %s: it has ended at the provider and cannot be "
            "resumed after the cancelled closure", sub.pk,
        )
        _forget_renewal(sub, at_ms)
        return
    if not measured.is_renewing:
        try:
            provider = get_provider()
            with provider.bounded_calls():
                provider.resume_subscription(sub.stripe_subscription_id)
        except NotImplementedError:
            why = (
                "the payment provider cannot resume a subscription, so it ends at "
                "its period end although the account closure was cancelled"
            )
            if measured.outcome == MEASURED:
                raise _pending(sub.pk, what, f"{why}: resume it at the provider") from None
            _require_release(sub.pk, sub.stripe_subscription_id, what, why)
            # The row is left as it is: what the operator did is not known here.
            _forget_renewal(sub, at_ms)
            return
        except Exception as exc:  # noqa: BLE001 — any failure means "not confirmed"
            raise _pending(sub.pk, what, _name(exc)) from None
    _write(sub, {"cancel_at_period_end": False, "cancelled_at": None})
    _forget_renewal(sub, at_ms)
    logger.info("subscription row %s renews again: the closure was cancelled", sub.pk)


# ─── Erasure ───────────────────────────────────────────────


@dataclass(frozen=True)
class Stopped:
    """One row as it was when its provider subscription was stopped.

    ``state`` is None for a row that names no provider subscription.
    """

    subscription_id: Optional[str]
    customer_id: Optional[str]
    state: Optional[str] = None


def stop_charges_for_erasure(user_id) -> tuple[dict, dict]:
    """End every subscription and expire the open checkouts of an account.

    Returns ``({row pk: Stopped}, {session row pk: session id})``. A row is a
    ``Subscription``, or the record of one that has none. All are attempted
    before the first failure is raised: one that cannot be stopped must not
    keep another charging.
    """
    failures, stopped, sessions = [], {}, {}
    rows, others = _subscriptions_of(user_id)
    for sub in [*rows, *others]:
        # A row without a provider subscription id costs no provider call. The
        # provider is asked whatever the local status says.
        state = None
        try:
            if sub.stripe_subscription_id:
                state = _stop(sub, "ERASURE_SUBSCRIPTION_CANCEL")[0]
        except SubscriptionCancelPending as exc:
            failures.append(exc)
            continue
        stopped[sub.pk] = Stopped(sub.stripe_subscription_id, sub.stripe_customer_id, state)
    known = {sub.stripe_customer_id for sub in [*rows, *others] if sub.stripe_customer_id}
    customer = next(iter(sorted(known)), None)
    for row, session_id in _sessions_of(user_id):
        try:
            _expire_checkout(row.pk, session_id, customer)
        except SubscriptionCancelPending as exc:
            failures.append(exc)
            continue
        sessions[row.pk] = session_id
    failures += _stop_unowned_duplicates(user_id, known)
    if failures:
        raise failures[0]
    return stopped, sessions


def _subscriptions_of(user_id) -> tuple[list, list]:
    from .account_links import subscriptions

    rows, others = subscriptions(user_id)
    return rows, [RowlessSubscription(pk, ref, cus) for ref, (pk, cus) in others.items()]


def _sessions_of(user_id) -> list:
    """``[(row, session id)]``. One past its lifetime too: it may have been paid."""
    from .account_links import session_rows

    return [
        (row, row.external_id.split(":", 1)[1])
        for row in session_rows(user_id).order_by("created_at", "pk")
    ]


def _stop_unowned_duplicates(user_id, customers: set) -> list:
    """Settle the recorded duplicates that no local row attributes to anybody.

    The provider's object says whose one is. The account's own is ended like
    its other subscriptions; one that names nobody known here gets the cancel at
    its period end it is on record for; another account's is left alone. Returns
    the failures.
    """
    from . import account_links
    from .erased_subjects import _user_exists, object_digest
    from .services import (
        MEASURED,
        MISSING,
        UNAVAILABLE,
        _confirm_loser_cancelled,
        _duplicate_owner,
        _provider_id,
        _read_provider_subscription,
        _unsettled_duplicate_subscriptions,
    )

    mine = set(account_links.subscriptions(user_id)[1])
    users, failures = set(account_links.account_ids(user_id)), []
    for loser in list(_unsettled_duplicate_subscriptions()):
        if loser in mine or account_links.is_linked(loser) or _duplicate_owner(loser, {}):
            continue
        pk = _records(ProviderGrant.SCOPE_DUPLICATE_SUBSCRIPTION).get(external_id=loser).pk
        measured = _read_provider_subscription(loser, bounded=True)
        if measured.outcome == UNAVAILABLE:
            failures.append(_pending(
                pk, "the owner of a duplicate subscription", "the provider could not be read"
            ))
            continue
        if measured.outcome == MISSING:
            continue
        obj = (measured.subscription or {}) if measured.outcome == MEASURED else {}
        named = str((obj.get("metadata") or {}).get("user_id") or "")
        customer = _provider_id(obj.get("customer"))
        own = named in users or (customer and customer in customers)
        if not own and (
            named and _user_exists(named)
            or customer and Subscription.objects.filter(
                stripe_customer_id=customer, user__isnull=False
            ).exists()
        ):
            continue
        try:
            _stop(
                RowlessSubscription(pk, loser, customer), "ERASURE_SUBSCRIPTION_CANCEL",
                at_period_end=None if own else True,
            )
        except SubscriptionCancelPending as exc:
            failures.append(exc)
            continue
        if own:
            _record(ProviderGrant.SCOPE_ERASED_OBJECT, object_digest(loser))
        _confirm_loser_cancelled(loser)
    return failures


def require_nothing_new(user_id, stopped: dict) -> None:
    """Raise when a subscription appeared since *stopped* was measured."""
    rows, others = _subscriptions_of(user_id)
    for sub in [*rows, *others]:
        if sub.pk not in stopped:
            raise _pending(sub.pk, "the provider cancel", "it was recorded meanwhile")


def still_ending(stopped: dict) -> set:
    """The provider ids of subscriptions that end only at their period end."""
    return {s.subscription_id for s in stopped.values() if s.state == ENDING}


def _ask_to_expire(session_id: str) -> str:
    from .services import get_provider

    provider = get_provider()
    with provider.bounded_calls():
        return provider.expire_checkout_session(session_id)


def _ask_state(session_id: str) -> str:
    from .services import get_provider

    provider = get_provider()
    with provider.bounded_calls():
        return provider.checkout_session_state(session_id)


def _expire_checkout(row_pk, session_id: str, customer_id: Optional[str]) -> None:
    from .providers.base import (
        CHECKOUT_ALREADY_EXPIRED,
        CHECKOUT_EXPIRED,
        CHECKOUT_MISSING,
        CHECKOUT_OPEN,
    )

    from .services import _checkout_is_applied

    what = "the checkout expiry"
    try:
        try:
            answer = _ask_to_expire(session_id)
        except NotImplementedError:
            answer = _ask_state(session_id)
    except NotImplementedError:
        _require_release(
            row_pk, session_id, what,
            "the payment provider can neither expire nor read a checkout session",
        )
        return
    except Exception as exc:  # noqa: BLE001 — any failure means "not confirmed"
        raise _pending(row_pk, what, _name(exc)) from None
    if answer == CHECKOUT_MISSING:
        _confirm_missing(row_pk, session_id, customer_id, what)
    elif answer == CHECKOUT_OPEN:
        raise _pending(row_pk, what, "it is open and the payment provider cannot expire it")
    elif answer not in (CHECKOUT_EXPIRED, CHECKOUT_ALREADY_EXPIRED):
        if _checkout_is_applied(session_id):
            return
        raise _pending(
            row_pk, what,
            "the session is paid or being paid and its event is not applied yet; if it "
            "does not come, send it again from the provider",
        )


def forget_checkouts(user_id, sessions: dict) -> None:
    """Delete the records of expired sessions; a newer one holds the erasure."""
    from .account_links import session_rows

    rows = ProviderGrant.objects.filter(pk__in=session_rows(user_id).values("pk"))
    newer = rows.exclude(pk__in=list(sessions)).values_list("pk", flat=True).first()
    if newer is not None:
        raise _pending(newer, "the checkout expiry", "it was opened meanwhile")
    rows.delete()


# ─── The operator ──────────────────────────────────────────


@dataclass
class HeldRow:
    """What ``billing_release_erasure`` found and is about to do.

    :meth:`lines` names local rows and statuses only, no provider id.
    """

    row_id: object
    kind: str
    ref: str = field(repr=False)
    customer_id: Optional[str] = field(repr=False)
    owner: str
    waits: bool
    provider: str = "not asked"
    unread: bool = False
    action: Optional[str] = None
    refusal: str = ""

    def lines(self) -> list:
        about = {
            ErasureRelease.ACTION_RELEASE:
                "record that it need not wait for this row; nothing is sent to the provider",
            ErasureRelease.ACTION_EXPIRE:
                "expire this checkout session at the provider and record it",
        }.get(self.action, f"do nothing: {self.refusal}")
        if self.unread and self.action == ErasureRelease.ACTION_RELEASE:
            about += (
                ". The library cannot see whether it still charges: end it at the "
                "provider first"
            )
        return [
            f"row: {self.row_id} ({self.kind})",
            f"owner: {self.owner}",
            f"provider: {self.provider}",
            f"about to: {about}",
        ]


def _linked_owner(row_pk) -> Optional[str]:
    """The digest of the account a detached ``Subscription`` row belongs to."""
    link = _records(ProviderGrant.SCOPE_ACCOUNT_ROW).filter(
        external_id__endswith=f":subscription:{row_pk}"
    ).first()
    return link.external_id.split(":", 1)[0] if link is not None else None


def _survivor_of(user_id) -> Optional[str]:
    link = _records(ProviderGrant.SCOPE_ACCOUNT_MERGED).filter(
        external_id__endswith=f":{user_id}"
    ).first()
    return link.external_id.split(":", 1)[0] if link is not None else None


def _held_row(row_pk) -> HeldRow:
    from .erased_subjects import account_digest
    from .services import _checkout_session_rows

    kind, ref, digest = "subscription", "", None
    sub = Subscription.objects.filter(pk=row_pk).first()
    if sub is not None and sub.stripe_subscription_id:
        ref = sub.stripe_subscription_id
        if sub.user_id:
            digest = account_digest(sub.user_id)
        else:
            digest = _linked_owner(sub.pk)
    else:
        row = ProviderGrant.objects.filter(
            pk=row_pk, provider=ProviderGrant.PROVIDER_LOCAL
        ).first()
        owner, _, ref = row.external_id.partition(":") if row is not None else ("", "", "")
        if row is not None and row.scope == ProviderGrant.SCOPE_ACCOUNT_SUBSCRIPTION:
            digest = owner
            sub = Subscription.objects.filter(pk__in=[
                link.rsplit(":", 1)[1] for link in _records(ProviderGrant.SCOPE_ACCOUNT_ROW)
                .filter(external_id__startswith=f"{digest}:subscription:")
                .values_list("external_id", flat=True)
            ]).first()
        elif ref and _checkout_session_rows(owner).filter(pk=row_pk).exists():
            kind = "checkout session"
            digest = _survivor_of(owner) or account_digest(owner)
            sub = Subscription.objects.filter(user_id=owner).first()
        else:
            raise ValueError(f"row {row_pk} is no subscription or checkout session on record")
    state = _waiting_state(digest, sub)
    own_row = f"subscription row {sub.pk} ({sub.status})" if sub is not None else (
        "no subscription row"
    )
    return HeldRow(
        row_id=row_pk, kind=kind, ref=ref,
        customer_id=sub.stripe_customer_id if sub is not None else None,
        owner=f"{own_row}; {state or 'active: no erasure or closure is waiting'}",
        waits=state is not None,
    )


def _waiting_state(digest: Optional[str], sub: Optional[Subscription]) -> Optional[str]:
    for scope, state in (
        (ProviderGrant.SCOPE_ERASURE_WAITING, "an erasure is waiting"),
        (ProviderGrant.SCOPE_CLOSURE_OPEN, "its closure has started"),
    ):
        if digest and _records(scope).filter(external_id=digest).exists():
            return state
    if sub is not None and sub.stripe_subscription_id and _renewal_rows(
        sub, ProviderGrant.SCOPE_CLOSURE_RENEWAL_OFF
    ).exists():
        return "its closure was cancelled and the renewal is still off"
    return None


def _denied(held: HeldRow) -> None:
    """The provider has no such object: does it know the customer?"""
    try:
        known = _known_customer(held.customer_id)
    except Exception as exc:  # noqa: BLE001 — not an answer
        held.provider = "has no such object; the customer could not be read"
        held.refusal = f"the customer read failed ({_name(exc)}); try again"
        return
    if known:
        held.provider = "has no such object and knows the customer"
        held.refusal = "nothing to release, the next delivery passes this row"
        return
    held.provider = "knows neither the object nor, as far as can be read, its customer"
    held.action = ErasureRelease.ACTION_RELEASE


def _examine_subscription(held: HeldRow) -> None:
    from .providers.base import PaymentProvider
    from .services import MISSING, UNAVAILABLE, UNSUPPORTED, _read_provider_subscription
    from .services import get_provider

    measured = _read_provider_subscription(held.ref, bounded=True)
    if measured.outcome == MISSING:
        _denied(held)
    elif measured.outcome == UNAVAILABLE:
        held.provider = "could not be read"
        held.refusal = "the provider did not answer; try again"
    elif measured.outcome == UNSUPPORTED:
        held.provider, held.unread = "cannot read a subscription", True
        provider = type(get_provider())
        if all(
            getattr(provider, name) is not getattr(PaymentProvider, name)
            for name in ("cancel_subscription_now", "resume_subscription")
        ):
            held.refusal = "the adapter can cancel and resume it, so the next delivery does"
        else:
            held.action = ErasureRelease.ACTION_RELEASE
    else:
        held.provider = "says the subscription " + (
            "is live" if measured.is_live else "has ended"
        )
        held.refusal = (
            "a subscription the provider can read is not released"
            if measured.is_live else "nothing to release, the next delivery passes this row"
        )


def _examine_session(held: HeldRow, expire: bool) -> None:
    from .providers.base import CHECKOUT_EXPIRED, CHECKOUT_MISSING, CHECKOUT_OPEN

    try:
        state = _ask_state(held.ref)
    except NotImplementedError:
        held.provider, held.unread = "cannot read a checkout session", True
        held.action = ErasureRelease.ACTION_RELEASE
    except Exception as exc:  # noqa: BLE001 — not an answer
        held.provider = "could not be read"
        held.refusal = f"the provider did not answer ({_name(exc)}); try again"
    else:
        if state == CHECKOUT_MISSING:
            _denied(held)
        elif state == CHECKOUT_OPEN:
            held.provider = "says the session is open and can be paid"
            held.refusal = "an open session is not released; --expire ends it"
            held.action = ErasureRelease.ACTION_EXPIRE if expire else None
        elif state == CHECKOUT_EXPIRED:
            held.provider = "says the session has expired"
            held.refusal = "nothing to release, the next delivery passes this row"
        else:
            held.provider = "says the session is paid"
            held.refusal = "its own event is still to come and has to be applied first"
    if expire and held.action == ErasureRelease.ACTION_RELEASE:
        held.action, held.refusal = None, "there is no open session to expire; leave out --expire"


def release_held_erasure(
    row_pk, *, actor, reason: str, expire: bool = False, announce=None
) -> tuple[ErasureRelease, bool]:
    """Settle, by an operator's decision, a row an erasure or closure waits for.

    ``(audit record, created)``. The provider is only read. A row it denies
    together with its customer, or an adapter that cannot tell, is released:
    a record, nothing is sent. An open checkout session is expired at the
    provider, and only with *expire*. Anything else raises ``ValueError``.

    An account without a waiting erasure or closure is refused before the
    provider is asked anything, with *expire* too: a mistyped key must not
    reach a customer. *announce* receives the lines of :class:`HeldRow` before
    anything is done.
    """
    from .erased_subjects import object_digest
    from .providers.base import CHECKOUT_ALREADY_EXPIRED, CHECKOUT_EXPIRED
    from .services import _actor_id

    actor_id = _actor_id(actor)
    reason = str(reason or "").strip()
    if not reason or "@" in reason:
        raise ValueError("a reason is required, without an e-mail address: it is kept")
    held = _held_row(row_pk)
    if not held.waits:
        held.refusal = "no erasure or closure of this account is waiting"
    elif held.kind == "subscription":
        if expire:
            held.refusal = "--expire is for checkout sessions"
        else:
            _examine_subscription(held)
    else:
        _examine_session(held, expire)
    if announce is not None:
        announce(held.lines())
    if held.action is None:
        raise ValueError(held.refusal)
    if held.action == ErasureRelease.ACTION_EXPIRE:
        try:
            answer = _ask_to_expire(held.ref)
        except Exception as exc:  # noqa: BLE001 — not confirmed
            raise ValueError(f"the expiry is not confirmed ({_name(exc)})") from None
        if answer not in (CHECKOUT_EXPIRED, CHECKOUT_ALREADY_EXPIRED):
            raise ValueError("the session is paid or gone; run the command again")
    release, created = ErasureRelease.objects.get_or_create(
        row_id=held.row_id, object_digest=object_digest(held.ref), action=held.action,
        defaults={"actor": actor_id, "reason": reason},
    )
    logger.warning(
        "row %s: %s by actor %s (%s)", held.row_id, held.action, actor_id, release.pk
    )
    return release, created


def detach_erased_subscription(sub: Subscription, stopped: dict, pseudonym: str) -> None:
    """Blank the provider ids of a locked row whose cancel is confirmed.

    An id that was never recorded stays NULL, so that "" keeps meaning
    "there was one"; :func:`audit_closed_accounts` reads the difference.
    """
    seen = stopped.get(sub.pk)
    if seen is None or (seen.subscription_id, seen.customer_id) != (
        sub.stripe_subscription_id, sub.stripe_customer_id,
    ):
        raise _pending(sub.pk, "the provider cancel", "its provider ids changed meanwhile")
    fields = {"user": None, "user_pseudonym": pseudonym}
    if sub.stripe_subscription_id:
        fields.update(_stopped_fields(sub, seen.state))
        _renewal_rows(sub).delete()
        fields["stripe_subscription_id"] = ""
    if sub.stripe_customer_id:
        fields["stripe_customer_id"] = ""
    _write(sub, fields)


def forget_closure_cancellations(user_id) -> None:
    """Drop the records that name the erased user."""
    _cancellations(user_id).delete()


# ─── Audit ─────────────────────────────────────────────────

LOOKS_LIVE = "looks live"
CANNOT_BE_JUDGED = "cannot be judged"
AUDIT_RENEWAL_OFF = "renewal off"
AUDIT_ENDED = "ended"
NO_PROVIDER_SUBSCRIPTION = "no provider subscription recorded"
AUDIT_OUTCOMES = (
    LOOKS_LIVE, CANNOT_BE_JUDGED, AUDIT_RENEWAL_OFF, AUDIT_ENDED, NO_PROVIDER_SUBSCRIPTION,
)


def _judge(sub: Subscription) -> str:
    from .services import _DEAD_STATUSES

    if sub.status in _DEAD_STATUSES:
        return AUDIT_ENDED
    if sub.cancel_at_period_end:
        return AUDIT_RENEWAL_OFF
    if sub.stripe_subscription_id:
        return LOOKS_LIVE
    default_plan = Subscription._meta.get_field("plan").get_default()
    blanked = sub.stripe_subscription_id == "" and sub.plan != default_plan
    provider_wrote = sub.last_provider_event_at or sub.current_period_end
    return CANNOT_BE_JUDGED if blanked or provider_wrote else NO_PROVIDER_SUBSCRIPTION


def audit_closed_accounts() -> dict:
    """``{outcome: [row pk, ...]}`` for subscriptions of closed or erased accounts.

    Reads local rows only: a row without an owner, or whose owner is
    inactive. What the provider holds is not known here.
    """
    from django.contrib.auth import get_user_model

    scope = Q(user__isnull=True)
    if any(f.name == "is_active" for f in get_user_model()._meta.get_fields()):
        scope |= Q(user__is_active=False)
    found = {outcome: [] for outcome in AUDIT_OUTCOMES}
    for sub in Subscription.objects.filter(scope).order_by("created_at", "pk").iterator():
        found[_judge(sub)].append(sub.pk)
    return found


__all__ = [
    "AUDIT_OUTCOMES",
    "Stopped",
    "SubscriptionCancelPending",
    "audit_closed_accounts",
    "closure_cancelled",
    "closure_started",
    "detach_erased_subscription",
    "forget_checkouts",
    "forget_closure_cancellations",
    "forget_waiting",
    "note_waiting",
    "release_held_erasure",
    "require_nothing_new",
    "still_ending",
    "stop_charges_for_erasure",
]
