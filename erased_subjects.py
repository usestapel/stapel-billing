"""Provider events about an erased or unknown account are not stored.

The provider keeps sending events after an erasure: the cancel's own, a last
invoice, a refund, a dispute. Nothing here links them to the erased account
any more, so the erasure leaves keyed digests (``gdpr.pseudonymize``) of the
user id and of the provider ids it knew, as ``ProviderGrant`` rows. An event is

* ``erased`` when it holds an id with such a digest, anywhere in its object;
* ``unknown`` when its metadata names a user this service does not have, and
  no subscription or payment of an existing user is behind it;
* kept otherwise. A new customer's event names an existing user, or no user at
  all (then it is stored as ever: an event may precede the row it belongs to).

The webhook view asks before it stores and again after the last write. The
erasure commits its digests, then sweeps once more. Whichever of the two is
later sees the other, so an event that arrives in between is removed too.
"""
from __future__ import annotations

import logging
from typing import Iterable, Optional

from django.core.exceptions import ValidationError
from django.db.models import Q

from .gdpr import ERASED_PAYLOAD, pseudonymize
from .models import (
    PendingSubscriptionPeriod,
    ProviderGrant,
    StripeWebhookEvent,
    Subscription,
    Transaction,
)

logger = logging.getLogger(__name__)

ERASED = "erased"
UNKNOWN = "unknown"

#: Where a provider object names itself or another one of the same customer.
_ID_FIELDS = (
    "id", "customer", "subscription", "invoice", "latest_invoice",
    "payment_intent", "charge", "latest_charge",
)
_MAX_ID_LENGTH = 255
_BATCH = 500


def _object_of(event) -> dict:
    data = event.get("data") if isinstance(event, dict) else None
    obj = data.get("object") if isinstance(data, dict) else None
    return obj if isinstance(obj, dict) else {}


def _read(node) -> tuple[set, set, set]:
    """``(strings, metadata user ids, client references)`` found in *node*."""
    strings, users, references = set(), set(), set()
    stack = [node]
    while stack:
        value = stack.pop()
        if isinstance(value, dict):
            metadata = value.get("metadata")
            if isinstance(metadata, dict) and metadata.get("user_id"):
                users.add(str(metadata["user_id"]))
            if value.get("client_reference_id"):
                references.add(str(value["client_reference_id"]))
            stack.extend(value.values())
        elif isinstance(value, (list, tuple)):
            stack.extend(value)
        elif isinstance(value, str) and 0 < len(value) <= _MAX_ID_LENGTH:
            strings.add(value)
    return strings, users, references


# ─── What the erasure leaves ───────────────────────────────


def _digests(scope: str):
    return ProviderGrant.objects.filter(provider=ProviderGrant.PROVIDER_LOCAL, scope=scope)


def remember_erased(user_id, provider_ids: Iterable[str]) -> None:
    """Leave the digests of an erased account. Idempotent."""
    rows = [(ProviderGrant.SCOPE_ERASED_USER, str(user_id))]
    rows += [(ProviderGrant.SCOPE_ERASED_OBJECT, ref) for ref in sorted(provider_ids)]
    ProviderGrant.objects.bulk_create(
        [
            ProviderGrant(
                provider=ProviderGrant.PROVIDER_LOCAL, scope=scope,
                external_id=pseudonymize(ref),
            )
            for scope, ref in rows
        ],
        ignore_conflicts=True, batch_size=_BATCH,
    )


def ledger_provider_ids(wallet_ids) -> set:
    """Provider ids on the ledger rows of *wallet_ids*, before they are scrubbed."""
    found = set()
    for metadata in Transaction.objects.filter(
        wallet_id__in=wallet_ids
    ).values_list("metadata", flat=True).iterator():
        if not isinstance(metadata, dict):
            continue
        found.update(
            value for key, value in metadata.items()
            if key.startswith("stripe_") and isinstance(value, str) and value
        )
        paid_by = metadata.get("paid_by")
        if isinstance(paid_by, dict):
            found.update(ref for ref in paid_by if ref)
    return found


def scrub_deliveries(provider_ids: Iterable[str], user_id=None) -> tuple[int, set]:
    """Erase stored events and parked periods of an account: ``(rows, ids seen)``.

    *ids seen* are the provider ids the erased payloads named: a later dispute
    names a charge only, and this is where that charge is still known.
    """
    ids = sorted(provider_ids)
    matching = Q(pk__in=[])
    if ids:
        for field in _ID_FIELDS:
            matching |= Q(**{f"payload__data__object__{field}__in": ids})
    if user_id:
        matching |= Q(payload__data__object__metadata__user_id=str(user_id))
        matching |= Q(payload__data__object__client_reference_id=str(user_id))
    pks, seen = [], set()
    for pk, payload in StripeWebhookEvent.objects.filter(matching).values_list(
        "pk", "payload"
    ).iterator():
        pks.append(pk)
        obj = _object_of(payload)
        for field in _ID_FIELDS:
            value = obj.get(field)
            value = value.get("id") if isinstance(value, dict) else value
            if isinstance(value, str) and value:
                seen.add(value)
    for start in range(0, len(pks), _BATCH):
        StripeWebhookEvent.objects.filter(pk__in=pks[start:start + _BATCH]).update(
            payload=ERASED_PAYLOAD, error=""
        )
    named = sorted(seen | set(ids))
    for start in range(0, len(named), _BATCH):
        part = named[start:start + _BATCH]
        PendingSubscriptionPeriod.objects.filter(
            Q(stripe_subscription_id__in=part) | Q(stripe_customer_id__in=part)
        ).delete()
    return len(pks), seen


# ─── What the webhook asks ─────────────────────────────────


def _erased_ids(event) -> tuple[set, bool]:
    """``(erased provider ids, an erased user is named)`` in *event*."""
    strings, users, references = _read(_object_of(event))
    named = {pseudonymize(ref): ref for ref in strings}
    known = _digests(ProviderGrant.SCOPE_ERASED_OBJECT).filter(external_id__in=list(named))
    people = [pseudonymize(ref) for ref in users | references]
    return (
        {named[digest] for digest in known.values_list("external_id", flat=True)},
        bool(people) and _digests(ProviderGrant.SCOPE_ERASED_USER).filter(
            external_id__in=people
        ).exists(),
    )


def _user_exists(user_id: str) -> bool:
    from django.contrib.auth import get_user_model

    try:
        return get_user_model().objects.filter(pk=user_id).exists()
    except (TypeError, ValueError, ValidationError):
        return False


def _has_a_payer(event) -> bool:
    """Is a subscription or payment of an existing user behind *event*?

    A merged account's id is gone while its subscription and payments live on
    under the surviving one.
    """
    from .services import _payment_transactions

    obj = _object_of(event)
    ids = list(_read(obj)[0])
    if Subscription.objects.filter(user__isnull=False).filter(
        Q(stripe_subscription_id__in=ids) | Q(stripe_customer_id__in=ids)
    ).exists():
        return True
    if Transaction.objects.filter(wallet__user__isnull=False).filter(
        Q(metadata__stripe_subscription_id__in=ids)
        | Q(metadata__stripe_invoice_id__in=ids)
        | Q(metadata__duplicate_of__in=ids)
    ).exists():
        return True
    return any(row.wallet.user_id is not None for row in _payment_transactions(obj))


def is_erased(event) -> bool:
    ids, user = _erased_ids(event)
    return user or bool(ids)


def refusal(event) -> Optional[str]:
    """:data:`ERASED`, :data:`UNKNOWN`, or None for an event to store."""
    if is_erased(event):
        return ERASED
    users = _read(_object_of(event))[1]
    if users and not any(map(_user_exists, users)) and not _has_a_payer(event):
        return UNKNOWN
    return None


def _means_a_charge(event) -> bool:
    obj, kind = _object_of(event), event.get("type")
    if obj.get("object") == "subscription" or str(kind).startswith("customer.subscription."):
        return (
            obj.get("status") not in ("canceled", "incomplete_expired")
            and obj.get("cancel_at_period_end") is not True
        )
    return kind in (
        "checkout.session.completed", "invoice.paid", "invoice.payment_succeeded",
    )


def drop(event, why: str) -> None:
    """Remove what earlier deliveries of an erased account left, and log.

    The line names the event only. It is an ERROR when the event says that
    the provider still charges: someone has to look at the provider.
    """
    if why == ERASED:
        ids, _user = _erased_ids(event)
        if ids:
            scrub_deliveries(ids)
        _recheck_duplicates(event)
    logger.log(
        logging.ERROR if _means_a_charge(event) else logging.INFO,
        "event %s (%s) is about an %s account: not stored, not applied",
        event.get("id"), event.get("type"), why,
    )


def _recheck_duplicates(event) -> None:
    """A recorded duplicate subscription is measured again, erased owner or not."""
    from django.db import transaction

    from .services import _is_recorded_loser, _settle_duplicate_subscription

    loser = _object_of(event).get("id")
    if isinstance(loser, str) and _is_recorded_loser(loser):
        transaction.on_commit(
            lambda: _settle_duplicate_subscription(loser, recheck=True), robust=True
        )


__all__ = [
    "ERASED",
    "UNKNOWN",
    "drop",
    "is_erased",
    "ledger_provider_ids",
    "refusal",
    "remember_erased",
    "scrub_deliveries",
]
