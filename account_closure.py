"""An account that closes or is erased stops being charged.

Three moments, one row (``Subscription`` is one per user):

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
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

from django.db import transaction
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
        logger.warning("could not read the provider customer", exc_info=True)
        raise _pending(row_pk, what, f"the customer: {type(exc).__name__}") from None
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


def _stop(sub: Subscription, setting: str, *, before_period_end=None) -> tuple[str, bool]:
    """Stop *sub* at the provider as *setting* says: ``(state, cancel sent)``."""
    from .services import MEASURED, MISSING, get_provider

    what = "the provider cancel"
    measured = _measure(sub, what)
    if measured.outcome == MISSING:
        logger.warning(
            "subscription row %s: the provider has no such subscription; "
            "nothing to cancel", sub.pk,
        )
        return ENDED, False
    if measured.outcome == MEASURED and not measured.is_live:
        return ENDED, False

    at_period_end = subscription_cancel_timing(setting) == CANCEL_AT_PERIOD_END
    if at_period_end:
        if measured.outcome == MEASURED and not measured.is_renewing:
            return ENDING, False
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
            return ENDED, False
        raise _pending(
            sub.pk, what,
            "the payment provider has no immediate cancel: implement "
            f"cancel_subscription_now or set {setting}='{CANCEL_AT_PERIOD_END}'",
        ) from None
    except Exception as exc:  # noqa: BLE001 — any failure means "not confirmed"
        logger.warning("provider cancel failed", exc_info=True)
        raise _pending(sub.pk, what, type(exc).__name__) from None
    return (ENDING if at_period_end else ENDED), True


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
# Both are ProviderGrant rows under PROVIDER_LOCAL and both leave with the
# erasure. "Renewal off" is written before the cancel is sent, so a cancel
# whose answer is lost is still known to be ours.


def _records(scope: str):
    return ProviderGrant.objects.filter(provider=ProviderGrant.PROVIDER_LOCAL, scope=scope)


def _renewal_off(sub: Subscription):
    return _records(ProviderGrant.SCOPE_CLOSURE_RENEWAL_OFF).filter(
        external_id=sub.stripe_subscription_id
    )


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


def _cancelled_since(user_id, started_ms: Optional[int]) -> bool:
    """Was a closure started at *started_ms* already cancelled?"""
    return started_ms is not None and any(
        int(ref.rsplit(":", 1)[1]) >= started_ms
        for ref in _cancellations(user_id).values_list("external_id", flat=True)
    )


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
    """The erasure of this account was requested and is not done yet."""
    _note(ProviderGrant.SCOPE_ERASURE_WAITING, user_id)


def forget_waiting(user_id) -> None:
    """The erasure is done."""
    _forget_notes(
        user_id, ProviderGrant.SCOPE_ERASURE_WAITING, ProviderGrant.SCOPE_CLOSURE_OPEN
    )


# ─── Closure ───────────────────────────────────────────────


def closure_started(user_id, started_ms: Optional[int] = None) -> None:
    """Stop the user's subscription for a closure. Idempotent; raises to be retried.

    *started_ms* is the event's own time: a delivery retried after the
    closure was cancelled does nothing.
    """
    sub = _provider_subscription_of(user_id)
    if sub is None:
        return
    if _cancelled_since(user_id, started_ms):
        logger.info("subscription row %s: that closure is already cancelled", sub.pk)
        return
    _note(ProviderGrant.SCOPE_CLOSURE_OPEN, user_id)
    ours = []

    def before_period_end():
        ours.append(True)
        _record(ProviderGrant.SCOPE_CLOSURE_RENEWAL_OFF, sub.stripe_subscription_id)

    state, sent = _stop(
        sub, "CLOSURE_SUBSCRIPTION_CANCEL", before_period_end=before_period_end
    )
    if not sent:
        return
    _write(sub, _stopped_fields(sub, state))
    logger.info("subscription row %s: %s after an account closure", sub.pk, state)
    if state == ENDING and ours and _cancelled_since(user_id, started_ms):
        # Cancelled while the provider was being asked.
        _resume(sub)


def closure_cancelled(user_id, cancelled_at: datetime) -> None:
    """Undo what :func:`closure_started` did. Idempotent; raises to be retried."""
    _forget_notes(user_id, ProviderGrant.SCOPE_CLOSURE_OPEN)
    sub = _provider_subscription_of(user_id)
    if sub is None:
        return
    moment = f"{user_id}:{int(cancelled_at.timestamp() * 1000)}"
    _record(ProviderGrant.SCOPE_CLOSURE_CANCELLED, moment)
    if _renewal_off(sub).exists():
        _resume(sub)


def _resume(sub: Subscription) -> None:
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
        _renewal_off(sub).delete()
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
            _renewal_off(sub).delete()
            return
        except Exception as exc:  # noqa: BLE001 — any failure means "not confirmed"
            logger.warning("provider resume failed", exc_info=True)
            raise _pending(sub.pk, what, type(exc).__name__) from None
    _write(sub, {"cancel_at_period_end": False, "cancelled_at": None})
    _renewal_off(sub).delete()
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
    """End the subscription and expire the open checkouts of an account.

    Returns ``({subscription row pk: Stopped}, {session row pk: session id})``.
    Both are attempted before the first failure is raised: a checkout that
    cannot be expired must not keep the subscription charging.
    """
    failure, stopped, sessions = None, {}, {}
    try:
        stopped = stop_subscriptions_for_erasure(user_id)
    except SubscriptionCancelPending as exc:
        failure = exc
    try:
        sessions = _expire_checkouts(user_id)
    except SubscriptionCancelPending as exc:
        failure = failure or exc
    if failure is not None:
        raise failure
    return stopped, sessions


def _expire_checkouts(user_id) -> dict:
    """Make every recorded open session unpayable: ``{row pk: session id}``.

    One that is paid or being paid holds the erasure: its own event is still to
    come, records the subscription and removes the row, and the retry ends it.
    """
    from .services import _checkout_session_rows

    customer = Subscription.objects.filter(user_id=user_id).values_list(
        "stripe_customer_id", flat=True
    ).first()
    done = {}
    for row in _checkout_session_rows(user_id).order_by("created_at", "pk"):
        session_id = row.external_id.split(":", 1)[1]
        if not _session_is_over(row):
            _expire_checkout(row.pk, session_id, customer)
        done[row.pk] = session_id
    return done


def _session_is_over(row: ProviderGrant) -> bool:
    """Past its lifetime: the provider has expired it."""
    from .services import _package_session_row_lifetime, _plan_checkout_row_lifetime

    lifetime = (
        _package_session_row_lifetime()
        if row.scope == ProviderGrant.SCOPE_PACKAGE_CHECKOUT_SESSION
        else _plan_checkout_row_lifetime()
    )
    return row.created_at <= timezone.now() - lifetime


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
        logger.warning("provider checkout expiry failed", exc_info=True)
        raise _pending(row_pk, what, type(exc).__name__) from None
    if answer == CHECKOUT_MISSING:
        _confirm_missing(row_pk, session_id, customer_id, what)
    elif answer == CHECKOUT_OPEN:
        raise _pending(row_pk, what, "it is open and the payment provider cannot expire it")
    elif answer not in (CHECKOUT_EXPIRED, CHECKOUT_ALREADY_EXPIRED):
        raise _pending(row_pk, what, "the session is paid or being paid")


def forget_checkouts(user_id, sessions: dict) -> None:
    """Delete the records of expired sessions; a newer one holds the erasure."""
    from .services import _checkout_session_rows

    rows = _checkout_session_rows(user_id)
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
    action: Optional[str] = None
    refusal: str = ""

    def lines(self) -> list:
        about = {
            ErasureRelease.ACTION_RELEASE:
                "record that it need not wait for this row; nothing is sent to the provider",
            ErasureRelease.ACTION_EXPIRE:
                "expire this checkout session at the provider and record it",
        }.get(self.action, f"do nothing: {self.refusal}")
        return [
            f"row: {self.row_id} ({self.kind})",
            f"owner: {self.owner}",
            f"provider: {self.provider}",
            f"about to: {about}",
        ]


def _held_row(row_pk) -> HeldRow:
    from .services import _checkout_session_rows

    sub = Subscription.objects.filter(pk=row_pk).first()
    if sub is not None and sub.stripe_subscription_id and sub.user_id:
        kind, ref, user_id = "subscription", sub.stripe_subscription_id, sub.user_id
    else:
        row = ProviderGrant.objects.filter(
            pk=row_pk, provider=ProviderGrant.PROVIDER_LOCAL
        ).first()
        user_id, _, ref = row.external_id.partition(":") if row is not None else ("", "", "")
        if not ref or not _checkout_session_rows(user_id).filter(pk=row_pk).exists():
            raise ValueError(f"row {row_pk} is no subscription or checkout session on record")
        kind = "checkout session"
        sub = Subscription.objects.filter(user_id=user_id).first()
    state = _waiting_state(user_id, sub)
    own_row = f"subscription row {sub.pk} ({sub.status})" if sub is not None else (
        "no subscription row"
    )
    return HeldRow(
        row_id=row_pk, kind=kind, ref=ref,
        customer_id=sub.stripe_customer_id if sub is not None else None,
        owner=f"{own_row}; {state or 'active: no erasure or closure is waiting'}",
        waits=state is not None,
    )


def _waiting_state(user_id, sub: Optional[Subscription]) -> Optional[str]:
    from .erased_subjects import account_digest

    notes = ProviderGrant.objects.filter(provider=ProviderGrant.PROVIDER_LOCAL)
    for scope, state in (
        (ProviderGrant.SCOPE_ERASURE_WAITING, "an erasure is waiting"),
        (ProviderGrant.SCOPE_CLOSURE_OPEN, "its closure has started"),
    ):
        found = notes.filter(scope=scope)
        if found.exists() and found.filter(external_id=account_digest(user_id)).exists():
            return state
    if sub is not None and sub.stripe_subscription_id and _renewal_off(sub).exists():
        return "its closure was cancelled and the renewal is still off"
    return None


def _denied(held: HeldRow) -> None:
    """The provider has no such object: does it know the customer?"""
    try:
        known = _known_customer(held.customer_id)
    except Exception as exc:  # noqa: BLE001 — not an answer
        held.provider = "has no such object; the customer could not be read"
        held.refusal = f"the customer read failed ({type(exc).__name__}); try again"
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
        held.provider = "cannot read a subscription"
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
        held.provider = "cannot read a checkout session"
        held.action = ErasureRelease.ACTION_RELEASE
    except Exception as exc:  # noqa: BLE001 — not an answer
        held.provider = "could not be read"
        held.refusal = f"the provider did not answer ({type(exc).__name__}); try again"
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
            raise ValueError(f"the expiry is not confirmed ({type(exc).__name__})") from None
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


def stop_subscriptions_for_erasure(user_id) -> dict:
    """End the user's provider subscription: ``{row pk: Stopped}``.

    A row without a provider subscription id costs no provider call. The
    provider is asked whatever the local status says.
    """
    stopped = {}
    for sub in Subscription.objects.filter(user_id=user_id):
        state = None
        if sub.stripe_subscription_id:
            state, _sent = _stop(sub, "ERASURE_SUBSCRIPTION_CANCEL")
        stopped[sub.pk] = Stopped(
            sub.stripe_subscription_id, sub.stripe_customer_id, state
        )
    return stopped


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
        _renewal_off(sub).delete()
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
    "stop_charges_for_erasure",
    "stop_subscriptions_for_erasure",
]
