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
from dataclasses import dataclass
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

    releases = ErasureRelease.objects.filter(row_id=row_pk)
    if not releases.exists():
        return None
    return releases.filter(object_digest=object_digest(ref)).first()


def _confirm_missing(row_pk, ref: str, customer_id: Optional[str], what: str) -> None:
    """Accept "no such object" only from the account that knows the customer.

    A key of another account gives the same answer. Raises unless the customer
    can be read (a deleted one too) or an operator released the row.
    """
    release = _release_of(row_pk, ref)
    if release is not None:
        logger.warning("row %s: released by an operator (%s)", row_pk, release.pk)
        return
    try:
        known = _known_customer(customer_id)
    except Exception as exc:  # noqa: BLE001 — any failure means "not confirmed"
        logger.warning("could not read the provider customer", exc_info=True)
        raise _pending(row_pk, what, f"the customer: {type(exc).__name__}") from None
    if not known:
        raise _pending(
            row_pk, what,
            "the provider knows neither the object nor its customer, as with a key "
            "of another account; if the account is right, see "
            f"manage.py billing_release_erasure {row_pk}",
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
        renewing = (
            measured.is_renewing if measured.outcome == MEASURED
            else not sub.cancel_at_period_end
        )
        if not renewing:
            return ENDING, False
        if before_period_end:
            before_period_end()
    try:
        provider = get_provider()
        with provider.bounded_calls():
            if at_period_end:
                provider.cancel_subscription(sub.stripe_subscription_id)
            else:
                provider.cancel_subscription_now(sub.stripe_subscription_id)
    except NotImplementedError:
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
    state, sent = _stop(
        sub, "CLOSURE_SUBSCRIPTION_CANCEL",
        before_period_end=lambda: _record(
            ProviderGrant.SCOPE_CLOSURE_RENEWAL_OFF, sub.stripe_subscription_id
        ),
    )
    if not sent:
        return
    _write(sub, _stopped_fields(sub, state))
    logger.info("subscription row %s: %s after an account closure", sub.pk, state)
    if state == ENDING and _cancelled_since(user_id, started_ms):
        # Cancelled while the provider was being asked.
        _resume(sub)


def closure_cancelled(user_id, cancelled_at: datetime) -> None:
    """Undo what :func:`closure_started` did. Idempotent; raises to be retried."""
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
            logger.error(
                "subscription row %s: the payment provider cannot resume a "
                "subscription; it ends at its period end although the account "
                "closure was cancelled", sub.pk,
            )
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


def _expire_checkout(row_pk, session_id: str, customer_id: Optional[str]) -> None:
    from .providers.base import CHECKOUT_ALREADY_EXPIRED, CHECKOUT_EXPIRED, CHECKOUT_MISSING

    what = "the checkout expiry"
    try:
        answer = _ask_to_expire(session_id)
    except Exception as exc:  # noqa: BLE001 — any failure means "not confirmed"
        logger.warning("provider checkout expiry failed", exc_info=True)
        raise _pending(row_pk, what, type(exc).__name__) from None
    if answer == CHECKOUT_MISSING:
        _confirm_missing(row_pk, session_id, customer_id, what)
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


def release_held_erasure(row_pk, *, actor, reason: str) -> tuple[ErasureRelease, bool]:
    """Let an erasure pass a row whose object and customer the provider denies.

    ``(audit record, created)``. *row_pk* is the row the ERROR line names.
    Refused with ``ValueError`` unless the provider, asked again now, still
    answers so: an unreachable provider or a rejected key cannot be released.
    Covers the provider object the row names now, no later one. It is the
    person's word that the key belongs to the right account.
    """
    from .erased_subjects import object_digest
    from .providers.base import CHECKOUT_MISSING
    from .services import MISSING, _actor_id, _read_provider_subscription

    actor_id = _actor_id(actor)
    reason = str(reason or "").strip()
    if not reason or "@" in reason:
        raise ValueError("a reason is required, without an e-mail address: it is kept")
    sub = Subscription.objects.filter(pk=row_pk).first()
    if sub is not None and sub.stripe_subscription_id:
        ref, customer = sub.stripe_subscription_id, sub.stripe_customer_id
        missing = _read_provider_subscription(ref, bounded=True).outcome == MISSING
    else:
        row = ProviderGrant.objects.filter(
            pk=row_pk, provider=ProviderGrant.PROVIDER_LOCAL,
            scope__in=(ProviderGrant.SCOPE_PLAN_CHECKOUT_SESSION,
                       ProviderGrant.SCOPE_PACKAGE_CHECKOUT_SESSION),
        ).first()
        if row is None:
            raise ValueError(f"no erasure waits for row {row_pk}")
        user_id, ref = row.external_id.split(":", 1)
        customer = Subscription.objects.filter(user_id=user_id).values_list(
            "stripe_customer_id", flat=True
        ).first()
        missing = _ask_to_expire(ref) == CHECKOUT_MISSING
    if not missing or _known_customer(customer):
        raise ValueError(
            f"row {row_pk}: the provider does not deny both the object and its "
            "customer, so there is nothing to release"
        )
    release, created = ErasureRelease.objects.get_or_create(
        row_id=row_pk, object_digest=object_digest(ref),
        defaults={"actor": actor_id, "reason": reason},
    )
    logger.warning("row %s: erasure released by actor %s (%s)", row_pk, actor_id, release.pk)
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
    "release_held_erasure",
    "stop_charges_for_erasure",
    "stop_subscriptions_for_erasure",
]
