"""An account that closes or is erased stops being charged.

Three moments, one row (``Subscription`` is one per user):

* ``user.deletion_initiated``: the provider subscription is stopped the way
  ``CLOSURE_SUBSCRIPTION_CANCEL`` says (default: at the period end).
* ``user.deletion_cancelled``: a renewal this module turned off is turned on
  again. One the customer had turned off before the closure stays off.
* erasure (``gdpr.erase_subject``): the subscription is ended the way
  ``ERASURE_SUBSCRIPTION_CANCEL`` says (default: immediately) BEFORE the
  provider ids are blanked. Without a confirmed answer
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
from .models import ProviderGrant, Subscription, SubscriptionStatus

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


def _pending(sub: Subscription, what: str, why: str) -> SubscriptionCancelPending:
    message = f"subscription row {sub.pk}: {what} is not confirmed ({why})"
    logger.error("%s; it is retried", message)
    return SubscriptionCancelPending(message)


def _measure(sub: Subscription, what: str):
    """Read the provider's subscription, or raise when it did not answer."""
    from .services import UNAVAILABLE, _read_provider_subscription

    measured = _read_provider_subscription(sub.stripe_subscription_id, bounded=True)
    if measured.outcome == UNAVAILABLE:
        raise _pending(sub, what, "the provider could not be read")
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
            sub, what,
            "the payment provider has no immediate cancel: implement "
            f"cancel_subscription_now or set {setting}='{CANCEL_AT_PERIOD_END}'",
        ) from None
    except Exception as exc:  # noqa: BLE001 — any failure means "not confirmed"
        logger.warning("provider cancel failed", exc_info=True)
        raise _pending(sub, what, type(exc).__name__) from None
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
            raise _pending(sub, what, type(exc).__name__) from None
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
        raise _pending(sub, "the provider cancel", "its provider ids changed meanwhile")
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
    "forget_closure_cancellations",
    "stop_subscriptions_for_erasure",
]
