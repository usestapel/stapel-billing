"""What belongs to an account besides the rows its user id finds.

A ``Subscription`` loses its user when the user row is deleted or when the
account is folded into one that has its own; a duplicate subscription never
had a row. The links are ``ProviderGrant`` rows under a digest of the account
id (``erased_subjects``), written when the connection would be lost and
deleted by the erasure:

* ``account_row``: ``<digest>:<wallet|subscription>:<row pk>``;
* ``account_merged``: ``<digest of the survivor>:<merged user id>``;
* ``account_subscription``: ``<digest>:<provider subscription id>``, one no
  row names.
"""
from __future__ import annotations

import hashlib
import logging
import uuid
from typing import Iterable

from django.db import connection, transaction
from django.db.models import Q

from .models import (
    PendingSubscriptionPeriod,
    ProviderGrant,
    StripeWebhookEvent,
    Subscription,
    Transaction,
    Wallet,
)

logger = logging.getLogger(__name__)

_SCOPES = (
    ProviderGrant.SCOPE_ACCOUNT_ROW,
    ProviderGrant.SCOPE_ACCOUNT_MERGED,
    ProviderGrant.SCOPE_ACCOUNT_SUBSCRIPTION,
)


# ─── The lock ──────────────────────────────────────────────


def lock_accounts(user_ids: Iterable, *, exclusive: bool) -> None:
    """Until the transaction ends: an erasure alone, or webhooks together.

    Taken before any row lock. PostgreSQL only: SQLite has one writer, and on
    MySQL there is no account lock.
    """
    if connection.vendor != "postgresql":
        return
    keys = sorted(
        int.from_bytes(
            hashlib.sha256(f"stapel_billing.account:{user_id}".encode()).digest()[:8],
            "big", signed=True,
        )
        for user_id in set(map(str, user_ids))
    )
    name = "pg_advisory_xact_lock" if exclusive else "pg_advisory_xact_lock_shared"
    with connection.cursor() as cursor:
        for key in keys:
            cursor.execute(f"SELECT {name}(%s)", [key])


# ─── Records ───────────────────────────────────────────────


def _links(scope: str, user_id):
    from .erased_subjects import account_digest

    rows = ProviderGrant.objects.filter(provider=ProviderGrant.PROVIDER_LOCAL, scope=scope)
    if not rows.exists():  # no salt is made for a question
        return rows
    return rows.filter(external_id__startswith=f"{account_digest(user_id)}:")


def _refs(scope: str, user_id) -> dict:
    return {
        external_id.split(":", 1)[1]: pk
        for pk, external_id in _links(scope, user_id).values_list("pk", "external_id")
    }


def _link(scope: str, user_id, ref) -> None:
    from .erased_subjects import account_digest

    external_id = f"{account_digest(user_id)}:{ref}"
    if len(external_id) > ProviderGrant._meta.get_field("external_id").max_length:
        logger.error("an id is too long to be linked to its account (scope %s)", scope)
        return
    with transaction.atomic():
        ProviderGrant.objects.bulk_create(
            [ProviderGrant(pk=_link_pk(external_id), provider=ProviderGrant.PROVIDER_LOCAL,
                           scope=scope, external_id=external_id)],
            ignore_conflicts=True,
        )


def _link_pk(external_id: str) -> uuid.UUID:
    """The same key each time, also after a rollback: an ERROR line names it."""
    return uuid.uuid5(uuid.NAMESPACE_OID, f"stapel_billing:{external_id}")


def remember_rows(user_id) -> None:
    """Link the account's wallet and subscription before their user is gone."""
    for name, model in (("wallet", Wallet), ("subscription", Subscription)):
        for pk in model.objects.filter(user_id=user_id).values_list("pk", flat=True):
            _link(ProviderGrant.SCOPE_ACCOUNT_ROW, user_id, f"{name}:{pk}")


def remember_subscription(user_id, subscription_id) -> None:
    _link(ProviderGrant.SCOPE_ACCOUNT_SUBSCRIPTION, user_id, subscription_id)


def remember_merge(from_user_id, into_user_id, detached=None) -> None:
    """Everything linked to the merged account now belongs to the survivor."""
    from .erased_subjects import _account

    for scope in _SCOPES:
        for ref in _refs(scope, from_user_id):
            _link(scope, into_user_id, ref)
        _links(scope, from_user_id).delete()
    if detached is not None:
        _link(ProviderGrant.SCOPE_ACCOUNT_ROW, into_user_id, f"subscription:{detached.pk}")
    _link(ProviderGrant.SCOPE_ACCOUNT_MERGED, into_user_id, _account(from_user_id))


def forget(user_id) -> None:
    for scope in _SCOPES:
        _links(scope, user_id).delete()


def user_is_deleted(sender, instance, **kwargs) -> None:
    """``pre_delete`` of the user model, inside the transaction of the delete."""
    from .services import _lock_subscriptions_of

    # Django then clears the wallet's user before the subscription's: with the
    # subscription locked here, the order is that of the webhooks.
    _lock_subscriptions_of(instance.pk)
    remember_rows(instance.pk)


# ─── Questions ─────────────────────────────────────────────


def account_ids(user_id) -> list:
    """The account's id and the ids of the accounts folded into it."""
    return [str(user_id), *sorted(_refs(ProviderGrant.SCOPE_ACCOUNT_MERGED, user_id))]


def session_rows(user_id):
    """The checkout sessions on record, those of folded accounts included."""
    from .services import _checkout_session_rows

    rows = ProviderGrant.objects.none()
    for one in account_ids(user_id):
        rows = rows | _checkout_session_rows(one)
    return rows


def is_linked(subscription_id) -> bool:
    """Is this subscription on record as an account's?"""
    return ProviderGrant.objects.filter(
        provider=ProviderGrant.PROVIDER_LOCAL,
        scope=ProviderGrant.SCOPE_ACCOUNT_SUBSCRIPTION,
        external_id__endswith=f":{subscription_id}",
    ).exists()


def _linked_pks(name: str, user_id) -> list:
    return [
        ref.split(":", 1)[1] for ref in _refs(ProviderGrant.SCOPE_ACCOUNT_ROW, user_id)
        if ref.startswith(f"{name}:")
    ]


def wallets(user_id):
    return Wallet.objects.filter(
        Q(user_id=user_id) | Q(user__isnull=True, pk__in=_linked_pks("wallet", user_id))
    )


def _ledger_subscriptions(user_id) -> set:
    found = set()
    for metadata in Transaction.objects.filter(
        wallet__in=wallets(user_id)
    ).values_list("metadata", flat=True).iterator():
        if isinstance(metadata, dict):
            found.update(
                metadata[key] for key in ("stripe_subscription_id", "duplicate_of")
                if isinstance(metadata.get(key), str) and metadata[key]
            )
    return found


def _named_by_events(user_ids, customers: set) -> tuple[dict, set]:
    """``({subscription: customer}, ended ones)`` in the stored events and parked periods."""
    from .services import _invoice_subscription_id, _provider_id

    obj = "payload__data__object"
    named, ended, known = {}, set(), set(customers)
    matching = Q(**{f"{obj}__client_reference_id__in": user_ids})
    for path in ("metadata", "subscription_details__metadata",
                 "parent__subscription_details__metadata"):
        matching |= Q(**{f"{obj}__{path}__user_id__in": user_ids})
    for _ in range(2):  # by the user first, then by the customers this showed
        if known:
            matching |= Q(**{f"{obj}__customer__in": sorted(known)})
        for kind, payload in StripeWebhookEvent.objects.filter(matching).values_list(
            "event_type", "payload"
        ).iterator():
            found = payload["data"]["object"]
            customer = _provider_id(found.get("customer"))
            if customer:
                known.add(customer)
            if found.get("object") == "subscription" or kind.startswith(
                "customer.subscription."
            ):
                ref = _provider_id(found.get("id"))
                if found.get("status") in ("canceled", "incomplete_expired"):
                    ended.add(ref)
            else:
                ref = _invoice_subscription_id(found)
            if ref:
                named[ref] = customer or named.get(ref)
    for ref, customer in PendingSubscriptionPeriod.objects.filter(
        stripe_customer_id__in=sorted(known)
    ).values_list("stripe_subscription_id", "stripe_customer_id"):
        named.setdefault(ref, customer)
    return named, ended


def subscriptions(user_id) -> tuple[list, dict]:
    """``(rows, others)``: every provider subscription known to be the account's.

    *rows* are its ``Subscription`` rows, also those without a user. *others*
    maps an id no row of its names to ``(link pk, customer id)``. One that a
    stored event says has ended, or that another user's row names, is not
    among them.
    """
    ledger = _ledger_subscriptions(user_id)
    linked = _refs(ProviderGrant.SCOPE_ACCOUNT_SUBSCRIPTION, user_id)
    mine = Q(user_id=user_id) | Q(
        user__isnull=True, pk__in=_linked_pks("subscription", user_id)
    )
    customers = set(
        Subscription.objects.filter(mine).exclude(stripe_customer_id=None)
        .exclude(stripe_customer_id="").values_list("stripe_customer_id", flat=True)
    )
    named, ended = _named_by_events(account_ids(user_id), customers)
    found = {**dict.fromkeys(ledger | set(linked)), **named}
    rows = list(
        Subscription.objects.filter(
            mine | Q(user__isnull=True, stripe_subscription_id__in=sorted(found))
        ).order_by("pk")
    )
    on_a_row = set(
        Subscription.objects.filter(stripe_subscription_id__in=sorted(found))
        .values_list("stripe_subscription_id", flat=True)
    )
    customer = next((row.stripe_customer_id for row in rows if row.stripe_customer_id), None)
    from .erased_subjects import account_digest

    others = {
        ref: (linked.get(ref) or _link_pk(f"{account_digest(user_id)}:{ref}"),
              found[ref] or customer)
        for ref in sorted(set(found) - on_a_row - ended)
    }
    return rows, others


__all__ = [
    "account_ids",
    "forget",
    "is_linked",
    "lock_accounts",
    "remember_merge",
    "remember_rows",
    "remember_subscription",
    "session_rows",
    "subscriptions",
    "user_is_deleted",
    "wallets",
]
