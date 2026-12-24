"""Provider events about an erased or unknown account are not stored.

The provider keeps sending events after an erasure: the cancel's own, a last
invoice, a refund, a dispute. Nothing here links them to the erased account
any more, so the erasure leaves keyed digests (:class:`~.models.ErasureSalt`) of
the user id and of the provider ids it knew, as ``ProviderGrant`` rows. An event
is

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

import hashlib
import hmac
import logging
import secrets
from typing import Iterable, Optional

from django.core.exceptions import ValidationError
from django.db.models import Q

from .gdpr import ERASED_PAYLOAD
from .models import (
    ErasureRelease,
    ErasureSalt,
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
_CLAIM_BATCH = 50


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


class ErasureSaltMissing(RuntimeError):
    """The salt row is gone while digests made with it exist.

    Under a new salt those accounts would not be recognised and their events
    would be stored, so none is created and nothing is answered.
    """


#: Scopes whose ``external_id`` is or starts with a digest.
_DIGEST_SCOPES = (
    ProviderGrant.SCOPE_ERASED_USER,
    ProviderGrant.SCOPE_ERASED_OBJECT,
    ProviderGrant.SCOPE_ERASURE_WAITING,
    ProviderGrant.SCOPE_CLOSURE_OPEN,
    ProviderGrant.SCOPE_ACCOUNT_ROW,
    ProviderGrant.SCOPE_ACCOUNT_MERGED,
    ProviderGrant.SCOPE_ACCOUNT_SUBSCRIPTION,
)


def _salt(*, create: bool = False) -> Optional[str]:
    """The stored salt, or None when nothing was digested yet.

    *create* makes the first one.
    """
    stored = ErasureSalt.objects.filter(pk=1)
    row = stored.first()
    if row is None and (
        ErasureRelease.objects.exists()
        or ProviderGrant.objects.filter(
            provider=ProviderGrant.PROVIDER_LOCAL,
            scope__in=_DIGEST_SCOPES,
        ).exists()
    ):
        row = stored.first()  # another process may just have created both
        if row is None:
            raise ErasureSaltMissing(
                "billing_erasure_salt is empty but digests of erased accounts exist: "
                "restore the row (id 1) from a backup. Until then no webhook is "
                "stored and no erasure is answered."
            )
    if row is None and create:
        row, _ = ErasureSalt.objects.get_or_create(
            pk=1, defaults={"salt": secrets.token_hex(32)}
        )
    return row.salt if row is not None else None


def _digest(salt: str, ref) -> str:
    return hmac.new(salt.encode(), str(ref).encode(), hashlib.sha256).hexdigest()


def object_digest(ref) -> str:
    """The digest of one provider id, under the stored salt."""
    return _digest(_salt(create=True), ref)


def _account(user_id) -> str:
    """One spelling per account id."""
    from django.contrib.auth import get_user_model

    try:
        return str(get_user_model()._meta.pk.to_python(user_id))
    except (TypeError, ValueError, ValidationError):
        return str(user_id)


def account_digest(user_id) -> str:
    """The digest of one account id, under the stored salt."""
    return _digest(_salt(create=True), _account(user_id))


def _digests(scope: str):
    return ProviderGrant.objects.filter(provider=ProviderGrant.PROVIDER_LOCAL, scope=scope)


def remember_erased(user_ids: Iterable, provider_ids: Iterable[str]) -> None:
    """Leave the digests of an erased account. Idempotent."""
    salt = _salt(create=True)
    rows = [(ProviderGrant.SCOPE_ERASED_USER, _account(user_id)) for user_id in user_ids]
    rows += [(ProviderGrant.SCOPE_ERASED_OBJECT, ref) for ref in sorted(provider_ids)]
    ProviderGrant.objects.bulk_create(
        [
            ProviderGrant(
                provider=ProviderGrant.PROVIDER_LOCAL, scope=scope,
                external_id=_digest(salt, ref),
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


def forget_claims(provider_ids: Iterable[str], user_ids: Iterable) -> None:
    """Delete the claims that hold an id of an erased account.

    A claim stops a second event about one object; :func:`refusal` stops every
    event about these.
    """
    ids, users = sorted(provider_ids), list(user_ids)
    for start in range(0, len(ids), _CLAIM_BATCH):
        part = ids[start:start + _CLAIM_BATCH]
        matching = Q(external_id__in=[*part, *(f"dispute:{ref}" for ref in part)])
        for ref in part:
            matching |= Q(
                scope=ProviderGrant.SCOPE_REFUND_FACT, external_id__startswith=f"{ref}:"
            )
        ProviderGrant.objects.filter(matching).delete()
    for user_id in users:
        ProviderGrant.objects.filter(
            scope=ProviderGrant.SCOPE_NOTIFY_SUBSCRIPTION_ENDING,
            external_id__startswith=f"{user_id}:",
        ).delete()


def scrub_deliveries(provider_ids: Iterable[str], user_ids: Iterable = ()) -> tuple[int, set]:
    """Erase stored events and parked periods of an account: ``(rows, ids seen)``.

    *ids seen* are the provider ids the erased payloads named: a later dispute
    names a charge only, and this is where that charge is still known.
    """
    ids = sorted(provider_ids)
    matching = Q(pk__in=[])
    if ids:
        for field in _ID_FIELDS:
            matching |= Q(**{f"payload__data__object__{field}__in": ids})
    users = [str(user_id) for user_id in user_ids]
    if users:
        matching |= Q(payload__data__object__metadata__user_id__in=users)
        matching |= Q(payload__data__object__client_reference_id__in=users)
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
    salt = _salt()
    if salt is None:
        return set(), False
    strings, users, references = _read(_object_of(event))
    named = {_digest(salt, ref): ref for ref in strings}
    known = _digests(ProviderGrant.SCOPE_ERASED_OBJECT).filter(external_id__in=list(named))
    people = [_digest(salt, _account(ref)) for ref in users | references]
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


def _accounts_of(event) -> set:
    """The lock keys of the accounts a handler of *event* can write to."""
    from .services import _payment_transactions

    obj = _object_of(event)
    strings, users, references = _read(obj)
    ids = list(strings)
    found = {_account(ref) for ref in users | references}
    # A row without a user is locked by its own key.
    found |= {
        user_id or f"subscription:{pk}"
        for pk, user_id in Subscription.objects.filter(
            Q(stripe_subscription_id__in=ids) | Q(stripe_customer_id__in=ids)
        ).values_list("pk", "user_id")
    }
    if not found and ids:
        found = set(
            Transaction.objects.filter(wallet__user__isnull=False).filter(
                Q(metadata__stripe_subscription_id__in=ids)
                | Q(metadata__stripe_invoice_id__in=ids)
                | Q(metadata__duplicate_of__in=ids)
            ).values_list("wallet__user_id", flat=True)
        ) | {
            row.wallet.user_id for row in _payment_transactions(obj)
            if row.wallet.user_id is not None
        }
    return set(map(str, found))


def hold_off_erasures(event) -> None:
    """Keep the erasure of the accounts behind *event* out of this transaction.

    One that is running is waited for; :func:`is_erased` then sees it. Called
    before the first lock of the transaction.
    """
    from .account_links import lock_accounts

    locked = set()
    while True:
        accounts = _accounts_of(event) - locked
        if not accounts:
            return
        lock_accounts(accounts, exclusive=False)
        locked |= accounts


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


def _means_a_charge(event, why: str) -> bool:
    obj, kind = _object_of(event), event.get("type")
    if obj.get("object") == "subscription" or str(kind).startswith("customer.subscription."):
        return (
            obj.get("status") not in ("canceled", "incomplete_expired")
            and obj.get("cancel_at_period_end") is not True
        )
    return kind in (
        "checkout.session.completed", "invoice.paid", "invoice.payment_succeeded",
    ) or (why == ERASED and kind in (
        "checkout.session.async_payment_succeeded", "charge.succeeded",
        "payment_intent.succeeded",
    ))


#: A rate above zero under ``why="unknown"`` on a provider account that sells
#: other products too means that their events arrive here.
DROPPED_METRIC = "billing_webhook_events_dropped_total"


def drop(event, why: str) -> None:
    """Remove what earlier deliveries of an erased account left; count and log.

    The counter and the line beside it name nobody. An event that says the
    provider still charges is one ERROR line more, with the event's id, by
    which a person finds it at the provider.
    """
    from stapel_core.observability import metrics

    if why == ERASED:
        from .services import _provider_id

        ids, _user = _erased_ids(event)
        obj = _object_of(event)
        # What a handler's prepare step may have parked before it was refused.
        ids |= {ref for ref in (_provider_id(obj.get("subscription")),
                                _provider_id(obj.get("customer"))) if ref}
        if ids:
            scrub_deliveries(ids)
        _recheck_duplicates(event)
    metrics.counter(
        DROPPED_METRIC, labels={"why": why},
        description="Webhook events not stored: their account is erased or unknown",
    )
    logger.log(
        logging.WARNING if why == UNKNOWN else logging.INFO,
        "a webhook event about an %s account was dropped (%s): not stored, not "
        "applied", why, event.get("type"),
    )
    if _means_a_charge(event, why):
        logger.error(
            "dropped event %s says that the provider still charges an %s account: "
            "look it up at the provider", event.get("id"), why,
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
    "ErasureSaltMissing",
    "account_digest",
    "drop",
    "forget_claims",
    "hold_off_erasures",
    "is_erased",
    "ledger_provider_ids",
    "object_digest",
    "refusal",
    "remember_erased",
    "scrub_deliveries",
]
