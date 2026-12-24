"""Action subscriptions of the billing module — erasure, merge, and the payer's letter.

Wallets, transactions, holds and Stripe webhook payloads are this
package's slice of a person, so it is a data owner in the stapel-gdpr
sense: an erasure request for a subject it holds rows about must reach
those rows and come back with a receipt. Until 0.9.0 the only subscriber
here was `user.deleted`, the pre-0.5.0 account signal — an owner declared
in ``DATA_OWNERS`` that never answered the request the orchestrator
actually sends, discoverable only by waiting thirty days for the part to
time out.

Since 0.19.0 the three erasure-protocol handlers are not written here.
``apps.ready()`` calls ``stapel_core.gdpr.register_gdpr_owner("billing",
SUBJECT_TYPES, erase_subject)``, and core subscribes
``gdpr.erasure.requested``, ``gdpr.owner.probe`` and the deprecated
``user.deleted`` from one module — the same handlers this file used to
carry, down to the deterministic receipt id and the receipt inside the
erase's transaction. The probe is still answered by the subscriber that
erases, which is the whole evidence an ``alive`` carries. What stays ours
is :func:`stapel_billing.gdpr.erase_subject`.

What is left here is the rest of the account life cycle and the payer's
side of this module's own facts — a subscriber is only worth anything where
the thing it subscribes to is emitted, and an owner that emits a fact nobody
consumes is indistinguishable from an owner that emits nothing:

* ``user.merged`` — the other half of an account's life cycle. A merge
  MOVES credits to the surviving account instead of erasing them, and an
  owner that subscribed only to the deletion half has a silent, wrong
  answer for the other (``stapel_core.lifecycle.E001``). Routed through
  ``services.merge_wallets``, so the wallet's invariants have one
  implementation here too.
* ``user.deletion_initiated`` / ``user.deletion_cancelled``: a closing
  account's subscription stops renewing, and renews again when the closure
  is cancelled (:mod:`stapel_billing.account_closure`).
* ``payment.completed`` / ``payment.failed`` / ``subscription.changed`` /
  ``subscription.duplicate_detected`` — the receipt, the declined-card
  notice, the "your plan will not renew" notice and the "you had two
  subscriptions, this one continues" notice. See :mod:`stapel_billing.notifications` for why the subscriber
  belongs in this library and the template belongs upstream in
  stapel-notifications.

Handlers are idempotent — delivery is at-least-once (outbox retries,
broker redelivery) — and a redelivery reports the ``0`` rows it touched
rather than pretending it did the work twice.
"""
import logging

from stapel_core.comm import on_action

logger = logging.getLogger(__name__)


@on_action("user.merged")
def handle_user_merged(event):
    """Fold a merged account's wallet into the survivor's.

    ``user.merged`` (stapel-auth 0.30.0) is the opposite of ``user.deleted``:
    a guest account was folded into an account that already existed,
    ``from_user_id`` stops existing, and every row that named it belongs to
    ``into_user_id`` now. Nothing is erased. An owner that answered only the
    deletion half would leave the guest's credits in a wallet nobody can
    sign in to — money the customer paid for, invisible to them, and beyond
    the reach of any erasure they could later request
    (``stapel_core.lifecycle.E001``).

    **Merge policy — the credits move and the ledger says so.**
    :func:`stapel_billing.services.merge_wallets` moves the merged wallet's
    lots (not a summed integer: a lot carries its own expiry, and adding two
    balances would silently turn an expiring subscription bundle into
    non-expiring cash), moves the transactions, holds and debts with them,
    writes ONE explicit ``ADJUSTMENT`` row on the survivor for the change,
    and closes the merged wallet at zero with a ``merged_into`` stamp. A
    balance is never written silently here — a wallet that gained credits
    with no row saying why is a support answer nobody can give.

    **Exactly once, provably.** Delivery is at-least-once, so the same event
    WILL arrive twice, and a second credit is money the deployment did not
    receive. The guard is a deterministic idempotency key derived from the
    pair of account ids (:func:`~stapel_billing.services.merge_idempotency_key`,
    the same trick as ``_receipt_id`` above): the second delivery computes
    the same key, finds the ledger row the first one wrote, and returns
    zeroes without touching a lot.

    Malformed or missing ids are logged and dropped rather than raised on —
    a raise makes the bus redeliver a payload that can never succeed. An
    ``IntegrityError`` is deliberately NOT swallowed: it means the surviving
    account is not known to this service yet, which is an event that is
    early rather than poison, and redelivery is what fixes it.
    """
    from django.core.exceptions import ValidationError

    from .services import merge_wallets

    payload = event.payload or {}
    from_user_id = payload.get("from_user_id")
    into_user_id = payload.get("into_user_id")
    if not from_user_id or not into_user_id:
        logger.error(
            "user.merged event without both account ids: %s",
            getattr(event, "event_id", "?"),
        )
        return
    if str(from_user_id) == str(into_user_id):
        logger.error(
            "user.merged names one account twice (%s): %s",
            from_user_id, getattr(event, "event_id", "?"),
        )
        return

    try:
        counts = merge_wallets(
            from_user_id=str(from_user_id), into_user_id=str(into_user_id)
        )
    except (TypeError, ValueError, ValidationError):
        # ValidationError is in the list on purpose: a UUID column rejects a
        # malformed key with ValidationError, which is NOT a ValueError, and
        # a handler that caught only the latter would raise into the bus.
        logger.error(
            "user.merged with unusable ids (from=%r into=%r): %s",
            from_user_id, into_user_id, getattr(event, "event_id", "?"),
        )
        return
    logger.info(
        "billing merged %s credit(s) from user %s into %s (%s lot(s), "
        "%s transaction(s), %s hold(s), %s debt(s))",
        counts["credits"], from_user_id, into_user_id, counts["credit_lots"],
        counts["transactions"], counts["credit_holds"], counts["credit_debts"],
    )


@on_action("user.deletion_initiated")
def handle_deletion_initiated(event):
    """Stop the subscription of an account whose closure started.

    Raises until the provider confirmed, so the bus delivers it again. See
    :mod:`stapel_billing.account_closure`.
    """
    from .account_closure import closure_started

    user_id = (event.payload or {}).get("user_id")
    if not user_id:
        logger.error(
            "user.deletion_initiated without user_id: %s",
            getattr(event, "event_id", "?"),
        )
        return
    closure_started(user_id, getattr(event, "timestamp", None))


@on_action("gdpr.erasure.requested")
@on_action("user.deleted")
def note_erasure_requested(event):
    """Record that an account's erasure is waiting, before core's handler runs.

    ``billing_release_erasure`` acts only on such an account. The erasure
    itself deletes the record; an erasure that waits is rolled back whole, so
    it cannot write one.
    """
    from django.core.exceptions import ValidationError

    from .account_closure import note_waiting
    from .gdpr import SUBJECT_TYPES

    payload = event.payload or {}
    user_id = payload.get("user_id") or payload.get("subject_key")
    if user_id and payload.get("subject_type", "account") in SUBJECT_TYPES:
        try:
            note_waiting(user_id)
        except (TypeError, ValueError, ValidationError):
            pass  # not a key of this service; core's handler logs it


@on_action("user.deletion_cancelled")
def handle_deletion_cancelled(event):
    """Turn the renewal back on when the closure that turned it off is cancelled."""
    from .account_closure import closure_cancelled
    from .notifications import _parse_moment

    payload = event.payload or {}
    user_id = payload.get("user_id")
    cancelled_at = _parse_moment(payload.get("cancelled_at"))
    if not user_id or cancelled_at is None:
        logger.error(
            "user.deletion_cancelled without user_id/cancelled_at: %s",
            getattr(event, "event_id", "?"),
        )
        return
    closure_cancelled(user_id, cancelled_at)


# ─── Telling the payer ─────────────────────────────────────
#
# The three handlers below are the other half of the three facts this module
# already emits. Reasoning, seam choice and the idempotency rule live in
# :mod:`stapel_billing.notifications`; what follows is the wiring.
#
# They subscribe to the EXISTING facts rather than to a new "send an email"
# event, and that is the whole point: ``payment.completed`` is already
# emitted inside the webhook's atomic block through the transactional
# outbox, so a receipt is produced exactly when money was actually taken and
# committed. A second event emitted beside it could be emitted when the
# first one was not, and then the two would have to be kept in agreement
# forever.


class NotificationNotQueued(RuntimeError):
    """The bus refused a notification request. Transient, so: retry.

    A ``RuntimeError`` subclass, not a ``ValidationError`` — the comm layer
    treats ``ValidationError`` as "this payload can never work, park it",
    and a bus that was briefly down is the opposite of that
    (``stapel_core.comm.actions`` docstring, "ValidationError is never a
    retry signal").
    """


def _too_stale_to_send(timestamp, *, what: str, ref) -> bool:
    """True when this fact is too old to write to a human about.

    Checked BEFORE the claim, deliberately: the claim table means "a letter
    was sent", and a fact refused for age must not leave a row that says one
    was. Refusing is also permanent — age only grows — so there is nothing to
    reserve.

    Logged at ERROR with the remedy, never silently: "we did not tell a payer
    about their money" is exactly the class of silence this module exists to
    end, and a gate that prevents one silence by creating a quieter one has
    not helped.
    """
    from .notifications import NO_TIMESTAMP, staleness_refusal

    reason = staleness_refusal(timestamp)
    if reason is None:
        return False
    logger.error(
        "%s %s %s — NO LETTER SENT. The send-once claim cannot recognise a "
        "payment from before this subscriber existed, so an old replayed "
        "outbox row would otherwise mail a receipt long after the charge. "
        "%s Set STAPEL_BILLING['NOTIFY_MAX_AGE_SECONDS'] = 0 to send anyway.",
        what, ref, reason,
        "The fact carries no created_at, which this library's emit schema "
        "requires — the payload is malformed or hand-made."
        if reason == NO_TIMESTAMP else
        "If this is a live payment, the outbox is badly behind and that is "
        "the thing to fix.",
    )
    return True


def _claim_and_send(*, scope: str, external_id, notification_type, user_id, variables,
                    dedup_key=None):
    """Claim, publish, and undo the claim if the publish did not happen.

    The ordering is the load-bearing part. Claiming first is what makes a
    redelivery silent; releasing the claim on failure is what stops the
    claim from becoming a permanent record that a letter was sent when it
    was not. Between the two there is a window in which a process death
    loses the letter — small, and the alternative (publish first, claim
    after) loses the idempotency this task exists to provide.

    No claim is taken for a type stapel-notifications in this process does
    not register: it would accept the request and drop it, and the claim
    would then say a letter went out. The letter stays owed, and for
    ``billing.duplicate_subscription`` ``manage.py
    billing_request_duplicate_notices`` requests it once the type is
    registered. Returning (not raising) keeps the bus from redelivering a
    fact that cannot succeed before an upgrade.
    """
    from .models import ProviderGrant
    from .notifications import _send, types_not_registered_here
    from .services import claim_provider_object

    if types_not_registered_here((notification_type,)):
        logger.error(
            "%s for %s NOT requested: stapel-notifications in this process "
            "does not register the type and would drop it. No send-once "
            "claim is taken; register the type (upgrade stapel-notifications), "
            "then manage.py billing_request_duplicate_notices requests the "
            "duplicate-subscription letters still owed.",
            notification_type, external_id,
        )
        return False

    if not claim_provider_object(
        scope=scope,
        external_id=external_id,
        provider=ProviderGrant.PROVIDER_NOTIFY,
    ):
        logger.info(
            "%s for %s already sent — redelivery, nothing to do",
            notification_type, external_id,
        )
        return False

    if _send(notification_type, user_id=user_id, variables=variables, dedup_key=dedup_key):
        logger.info("%s queued for user %s (%s)", notification_type, user_id, external_id)
        return True

    ProviderGrant.objects.filter(
        provider=ProviderGrant.PROVIDER_NOTIFY, scope=scope,
        external_id=str(external_id),
    ).delete()
    raise NotificationNotQueued(
        f"{notification_type} for {external_id} was not accepted by the bus; "
        "the send-once claim has been released so a redelivery retries it."
    )


@on_action("payment.completed")
def handle_payment_completed_notification(event):
    """Tell the payer their payment went through.

    Keyed on ``transaction_id``: one ledger row is one payment, and it is
    the only id in this fact that is unique per charge. ``user_id`` would
    collapse a customer's whole history into one letter; the bus event id
    would defeat the point, because a redelivery carries a fresh one.
    """
    from .models import ProviderGrant
    from .notifications import TYPE_PAYMENT_SUCCEEDED, payment_succeeded_variables

    payload = event.payload or {}
    if payload.get("payment_id"):
        # A reference payment: its reference owner tells the payer (it knows
        # what was paid for); this receipt describes credit purchases.
        return
    user_id = payload.get("user_id")
    transaction_id = payload.get("transaction_id")
    if not user_id or not transaction_id:
        logger.error(
            "payment.completed without user_id/transaction_id (%s) — cannot "
            "address a receipt", getattr(event, "event_id", "?"),
        )
        return

    if _too_stale_to_send(
        payload.get("created_at"), what="payment.completed", ref=transaction_id
    ):
        return

    variables = payment_succeeded_variables(payload)
    if variables is None:
        logger.error(
            "payment.completed %s carries no usable amount — no receipt sent",
            transaction_id,
        )
        return

    _claim_and_send(
        scope=ProviderGrant.SCOPE_NOTIFY_PAYMENT,
        external_id=transaction_id,
        notification_type=TYPE_PAYMENT_SUCCEEDED,
        user_id=user_id,
        variables=variables,
    )


@on_action("payment.failed")
def handle_payment_failed_notification(event):
    """Tell the payer a charge was declined, and how to fix it.

    The adjacent silence, and the one with a live example: of six charges
    on one account, one succeeded only on the retry after an
    ``insufficient_funds`` decline. The customer was told about neither the
    failure nor the eventual success.

    Keyed on the provider object that failed (invoice or payment intent),
    so Stripe's own retry schedule — which fires this event again for the
    same invoice — does not mail the customer once a day about one card.
    """
    from .models import ProviderGrant
    from .notifications import TYPE_PAYMENT_FAILED, payment_failed_variables

    payload = event.payload or {}
    if payload.get("payment_id"):
        return  # a reference payment — see handle_payment_completed_notification
    user_id = payload.get("user_id")
    external_id = payload.get("invoice_id") or payload.get("payment_intent_id")
    if not user_id or not external_id:
        logger.error(
            "payment.failed without user_id/invoice_id (%s) — cannot address "
            "a notice", getattr(event, "event_id", "?"),
        )
        return

    if _too_stale_to_send(
        payload.get("created_at"), what="payment.failed", ref=external_id
    ):
        return

    variables = payment_failed_variables(payload)
    if variables is None:
        logger.error(
            "payment.failed %s carries no usable amount — no notice sent",
            external_id,
        )
        return

    # At most two letters per invoice: the first failure, and the attempt
    # after which the provider stops retrying. The final one has its own
    # claim, so it is sent even when the first letter already went out, and
    # only once however often the last attempt is redelivered.
    if payload.get("final_attempt") and payload.get("invoice_id"):
        external_id = f"{external_id}:final"

    _claim_and_send(
        scope=ProviderGrant.SCOPE_NOTIFY_PAYMENT_FAILED,
        external_id=external_id,
        notification_type=TYPE_PAYMENT_FAILED,
        user_id=user_id,
        variables=variables,
    )


@on_action("subscription.changed")
def handle_subscription_ending_notification(event):
    """Tell a subscriber their plan will not renew, and until when.

    ``cancel_at_period_end`` is the state in which a person has cancelled,
    is still fully entitled, and — until this handler — was never told when
    that stops. Two of three live subscriptions on the fleet this was found
    on were in exactly that state, with service owed weeks into the future.

    ``subscription.changed`` fires on every provider update, so the claim is
    keyed on ``(subscription, period_end)`` rather than on the event: a
    subscription touched eleven times during one period produces one letter
    about that period, and a RENEWED subscription that is cancelled again
    later has a new period end and therefore correctly gets a new letter.
    """
    from .models import ProviderGrant
    from .notifications import (
        TYPE_SUBSCRIPTION_ENDING,
        iso_date,
        subscription_ending_variables,
    )

    payload = event.payload or {}
    if not payload.get("cancel_at_period_end"):
        # Every other subscription change — a renewal, a plan switch, a
        # status move — is somebody else's letter or nobody's. Silence here
        # is a decision, not the bug this module fixes.
        return

    user_id = payload.get("user_id")
    period_end = iso_date(payload.get("current_period_end"))
    if not user_id or not period_end:
        logger.error(
            "subscription.changed is cancel_at_period_end but carries no "
            "user_id/current_period_end (%s) — a letter that cannot name the "
            "date it is about is worse than none",
            getattr(event, "event_id", "?"),
        )
        return

    # Staleness here is not a clock window, it is the letter's own subject.
    # "You keep full access until 28 September" posted in October is not a
    # late notice, it is a false one — and a replayed outbox row from before
    # this subscriber existed is exactly how that gets sent. No setting: a
    # period that has already ended is wrong for every host, and
    # NOTIFY_MAX_AGE_SECONDS = 0 must not switch a falsehood back on.
    from django.utils import timezone

    from .notifications import _parse_moment

    ends_at = _parse_moment(payload.get("current_period_end"))
    if ends_at is not None and ends_at <= timezone.now():
        logger.error(
            "subscription.changed for %s ends %s, which has already passed — "
            "NO LETTER SENT. Telling somebody they keep access until a date "
            "in the past is a false statement, not a late one; this is what a "
            "replayed outbox row from before 0.14.0 looks like.",
            user_id, period_end,
        )
        return

    variables = subscription_ending_variables(payload)
    if variables is None:
        return

    _claim_and_send(
        scope=ProviderGrant.SCOPE_NOTIFY_SUBSCRIPTION_ENDING,
        external_id=f"{user_id}:{period_end}",
        notification_type=TYPE_SUBSCRIPTION_ENDING,
        user_id=user_id,
        variables=variables,
    )


@on_action("subscription.duplicate_detected")
def handle_duplicate_subscription_notification(event):
    """Tell the customer which of their two subscriptions continues.

    Once per duplicate found at a paid checkout (keyed on the subscription
    that does not stay): which plan continues, and that the other one's
    renewal is being turned off (it will not renew). It claims no refund —
    returning the overlap is a person's step until a later release — and no
    credit. A duplicate found at a renewal gets no letter: that payment
    granted nothing and there may be no plan that continues. Without this
    letter a customer whose lower-plan purchase lost to the higher plan goes
    on paying the higher price against their latest action. A host that
    replaces this subscriber sends its own.
    """
    from .models import ProviderGrant
    from .notifications import (
        TYPE_DUPLICATE_SUBSCRIPTION,
        duplicate_subscription_variables,
    )

    payload = event.payload or {}
    user_id = payload.get("user_id")
    loser = payload.get("loser_subscription_id")
    if not user_id or not loser:
        logger.error(
            "subscription.duplicate_detected without user_id/"
            "loser_subscription_id (%s) — cannot address a letter",
            getattr(event, "event_id", "?"),
        )
        return
    if not payload.get("session_id"):
        # Found at a renewal (rule ``unattached_renewal``, or ``unmeasured``
        # from an invoice): that payment was booked without a grant and there
        # may be no plan that continues, so the letter would not be true.
        # No claim either; the review row and its ERROR line go to a person.
        logger.info(
            "subscription.duplicate_detected for %s (rule %s) found at a "
            "renewal: no letter, a person decides",
            loser, payload.get("rule"),
        )
        return
    if _too_stale_to_send(
        payload.get("detected_at"), what="subscription.duplicate_detected", ref=loser
    ):
        return
    _claim_and_send(
        scope=ProviderGrant.SCOPE_NOTIFY_DUPLICATE_SUBSCRIPTION,
        external_id=loser,
        notification_type=TYPE_DUPLICATE_SUBSCRIPTION,
        user_id=user_id,
        variables=duplicate_subscription_variables(payload),
        dedup_key=duplicate_letter_dedup_key(loser),
    )


def duplicate_letter_dedup_key(loser) -> str:
    """The ``dedup_key`` of every request for the letter about *loser*.

    The same for the subscriber and for ``billing_request_duplicate_notices``,
    so stapel-notifications delivers one of them within its window even when
    a send-once claim was released or replaced in between (a commit failure
    after the bus publish, a re-request with a cutoff set too late).
    """
    from .notifications import TYPE_DUPLICATE_SUBSCRIPTION

    return f"{TYPE_DUPLICATE_SUBSCRIPTION}:{loser}"


#: Outcomes of :func:`_request_owed_duplicate_notices`, per recorded duplicate.
NOTICE_REQUESTED = "requested"
NOTICE_WOULD_REQUEST = "would_request"
NOTICE_ALREADY_REQUESTED = "already_requested"
NOTICE_TYPE_NOT_REGISTERED = "type_not_registered"
NOTICE_REFUSED = "refused"
NOTICE_NOT_OWED = "not_owed"


def _request_owed_duplicate_notices(*, requested_before=None, dry_run: bool = False) -> list:
    """Request the duplicate-subscription letters still owed. Idempotent.

    Owed: a duplicate the library found at a paid checkout (not one found at
    a renewal, which gets no letter, nor one a person recorded by hand —
    that person tells the customer) with no send-once claim, which is
    what the subscriber leaves when stapel-notifications in its process did
    not register the type. With *requested_before* (a past moment, e.g. when
    a stapel-notifications that registers the type was deployed as another
    service), a claim taken before it is treated as owed too: such a request
    was accepted by the bus and dropped. Each letter is re-requested under a
    fresh claim taken now, so running this again with the same moment
    requests nothing twice.

    Returns ``(loser_subscription_id, user_id, outcome)`` tuples.
    """
    from django.db import transaction

    from .models import ProviderGrant
    from .notifications import (
        TYPE_DUPLICATE_SUBSCRIPTION,
        duplicate_subscription_variables,
        types_not_registered_here,
    )
    from .services import _duplicate_letter_payload

    scope = ProviderGrant.SCOPE_NOTIFY_DUPLICATE_SUBSCRIPTION
    claimed = dict(
        ProviderGrant.objects.filter(
            provider=ProviderGrant.PROVIDER_NOTIFY, scope=scope
        ).values_list("external_id", "created_at")
    )
    unregistered = bool(types_not_registered_here((TYPE_DUPLICATE_SUBSCRIPTION,)))
    results = []
    reviews = ProviderGrant.objects.filter(
        provider=ProviderGrant.PROVIDER_LOCAL,
        scope=ProviderGrant.SCOPE_DUPLICATE_SUBSCRIPTION,
    ).order_by("created_at", "external_id")
    for review in reviews:
        loser = review.external_id
        claimed_at = claimed.get(loser)
        stale_claim = (
            claimed_at is not None
            and requested_before is not None
            and claimed_at < requested_before
        )
        if claimed_at is not None and not stale_claim:
            continue
        payload = _duplicate_letter_payload(loser, review.created_at)
        if payload is None:
            results.append((loser, None, NOTICE_NOT_OWED))
            continue
        user_id = payload["user_id"]
        if unregistered:
            results.append((loser, user_id, NOTICE_TYPE_NOT_REGISTERED))
            continue
        if dry_run:
            results.append((loser, user_id, NOTICE_WOULD_REQUEST))
            continue
        try:
            with transaction.atomic():
                if stale_claim:
                    ProviderGrant.objects.filter(
                        provider=ProviderGrant.PROVIDER_NOTIFY,
                        scope=scope,
                        external_id=loser,
                        created_at__lt=requested_before,
                    ).delete()
                sent = _claim_and_send(
                    scope=scope,
                    external_id=loser,
                    notification_type=TYPE_DUPLICATE_SUBSCRIPTION,
                    user_id=user_id,
                    variables=duplicate_subscription_variables(payload),
                    dedup_key=duplicate_letter_dedup_key(loser),
                )
        except NotificationNotQueued:
            results.append((loser, user_id, NOTICE_REFUSED))
            continue
        results.append(
            (loser, user_id, NOTICE_REQUESTED if sent else NOTICE_ALREADY_REQUESTED)
        )
    return results


__all__ = [
    "handle_user_merged",
    "note_erasure_requested",
    "handle_deletion_initiated",
    "handle_deletion_cancelled",
    "handle_payment_completed_notification",
    "handle_payment_failed_notification",
    "handle_subscription_ending_notification",
    "handle_duplicate_subscription_notification",
    "NotificationNotQueued",
]
