"""Find customers charged by a provider subscription their row does not name.

Read-only: it writes nothing, here or at the provider.

    manage.py billing_report_duplicate_subscriptions
    manage.py billing_report_duplicate_subscriptions --json
    manage.py billing_report_duplicate_subscriptions --offline

Candidates come from the local journal first:

1. a subscription id on a user's plan ledger rows that is not the id on
   the user's subscription row;
2. a parked billing period (``PendingSubscriptionPeriod``) that no row names;
3. every recorded duplicate (``ProviderGrant`` scope
   ``duplicate_subscription``), with whether its cancel is confirmed and its
   review resolved;
4. subscription rows detached from their user (``user`` is NULL) that still
   name a provider subscription.

Webhook events left unprocessed with an error are listed beside them. Unless
``--offline``, each candidate is then re-read at the provider
(``services.measure_subscription``). What a person does with each case is in
MODULE.md, "Duplicate subscriptions".
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from typing import Optional

from django.core.management.base import BaseCommand

from ... import services
from ...models import (
    PendingSubscriptionPeriod,
    ProviderGrant,
    StripeWebhookEvent,
    Subscription,
    Transaction,
    TransactionType,
)

REASON_LEDGER = "ledger_names_another_subscription"
REASON_PARKED = "parked_period_without_row"
REASON_RECORDED = "recorded_duplicate"
REASON_DETACHED = "detached_row"


@dataclass
class Candidate:
    subscription_id: str
    user_id: Optional[str]
    reasons: list = field(default_factory=list)
    kept_subscription_id: Optional[str] = None
    recorded: bool = False
    cancel_confirmed: bool = False
    resolved: bool = False
    ledger_rows: int = 0
    ledger_amount_cents: int = 0
    outcome: str = "not_measured"
    status: Optional[str] = None
    cancel_at_period_end: Optional[bool] = None
    current_period_end: Optional[str] = None
    error: Optional[str] = None
    live: bool = False
    renewing: bool = False


def _local_grants(scope):
    return set(
        ProviderGrant.objects.filter(
            provider=ProviderGrant.PROVIDER_LOCAL, scope=scope
        ).values_list("external_id", flat=True)
    )


def collect_candidates() -> tuple[dict, list]:
    """Candidates by subscription id, and unprocessed webhook events."""
    found: dict[str, Candidate] = {}
    row_of_user = {
        str(user_id): sub_id or ""
        for user_id, sub_id in Subscription.objects.filter(
            user__isnull=False
        ).values_list("user_id", "stripe_subscription_id")
    }
    named = {sub_id for sub_id in row_of_user.values() if sub_id}

    def add(sub_id, user_id, reason):
        sub_id = str(sub_id)
        entry = found.setdefault(sub_id, Candidate(sub_id, user_id))
        if entry.user_id is None and user_id is not None:
            entry.user_id = user_id
        if reason not in entry.reasons:
            entry.reasons.append(reason)

    ledger = Transaction.objects.filter(
        type=TransactionType.SUBSCRIPTION_BONUS,
        wallet__user__isnull=False,
        metadata__has_key="stripe_subscription_id",
    ).values_list("wallet__user_id", "metadata__stripe_subscription_id")
    for user_id, sub_id in ledger.distinct():
        if sub_id and sub_id != row_of_user.get(str(user_id)):
            add(sub_id, str(user_id), REASON_LEDGER)

    for sub_id in PendingSubscriptionPeriod.objects.exclude(
        stripe_subscription_id__in=named
    ).values_list("stripe_subscription_id", flat=True):
        add(sub_id, None, REASON_PARKED)

    recorded = _local_grants(ProviderGrant.SCOPE_DUPLICATE_SUBSCRIPTION)
    cancelled = _local_grants(ProviderGrant.SCOPE_DUPLICATE_SUBSCRIPTION_CANCELLED)
    resolved = _local_grants(ProviderGrant.SCOPE_DUPLICATE_SUBSCRIPTION_RESOLVED)
    for sub_id in recorded:
        add(sub_id, None, REASON_RECORDED)

    for sub_id in (
        Subscription.objects.filter(user__isnull=True)
        .exclude(stripe_subscription_id=None)
        .exclude(stripe_subscription_id="")
        .values_list("stripe_subscription_id", flat=True)
    ):
        add(sub_id, None, REASON_DETACHED)

    for entry in found.values():
        rows = list(
            Transaction.objects.filter(
                metadata__stripe_subscription_id=entry.subscription_id
            ).values_list("wallet__user_id", "amount_cents")
        )
        entry.ledger_rows = len(rows)
        entry.ledger_amount_cents = sum(amount or 0 for _, amount in rows)
        if entry.user_id is None:
            owner = next((str(uid) for uid, _ in rows if uid), None)
            entry.user_id = owner
        if entry.user_id is not None:
            entry.kept_subscription_id = row_of_user.get(entry.user_id) or None
        entry.recorded = entry.subscription_id in recorded
        entry.cancel_confirmed = entry.subscription_id in cancelled
        entry.resolved = entry.subscription_id in resolved

    events = [
        {
            "stripe_event_id": event_id,
            "event_type": event_type,
            "received_at": received.isoformat() if received else None,
            "error": error,
        }
        for event_id, event_type, received, error in StripeWebhookEvent.objects.filter(
            processed_at__isnull=True
        )
        .exclude(error="")
        .order_by("received_at")
        .values_list("stripe_event_id", "event_type", "received_at", "error")
    ]
    return found, events


def measure(entry: Candidate) -> None:
    measured = services.measure_subscription(entry.subscription_id)
    entry.outcome = measured.outcome
    entry.error = measured.error
    if measured.outcome != services.MEASURED:
        return
    obj = measured.subscription or {}
    entry.status = str(obj.get("status") or "") or None
    entry.cancel_at_period_end = obj.get("cancel_at_period_end") is True
    end = services._stripe_period(obj)[1]
    entry.current_period_end = end.isoformat() if end else None
    entry.live = measured.is_live
    entry.renewing = measured.is_renewing


class Command(BaseCommand):
    help = (
        "Read-only: list customers charged by a provider subscription their "
        "subscription row does not name, measured at the provider."
    )

    def add_arguments(self, parser):
        parser.add_argument("--json", action="store_true", help="Print one JSON document.")
        parser.add_argument(
            "--offline",
            action="store_true",
            help="Do not ask the provider; list the local candidates only.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Accepted for symmetry: this command never writes.",
        )

    def handle(self, *args, **options):
        found, events = collect_candidates()
        offline = bool(options.get("offline"))
        if not offline:
            for entry in found.values():
                measure(entry)
        users = {entry.user_id for entry in found.values() if entry.user_id}
        summary = {
            "users": len(users),
            "candidates": len(found),
            "live_orphans": sum(1 for e in found.values() if e.live),
            "renewing": sum(1 for e in found.values() if e.renewing),
            "unprocessed_events": len(events),
            "measured": not offline,
        }
        ordered = sorted(found.values(), key=lambda e: (e.user_id or "", e.subscription_id))
        if options.get("json"):
            self.stdout.write(json.dumps(
                {
                    "read_only": True,
                    "candidates": [asdict(e) for e in ordered],
                    "unprocessed_events": events,
                    "summary": summary,
                },
                indent=2,
                sort_keys=True,
            ))
            return
        self.stdout.write("read-only: nothing is written here or at the provider")
        for entry in ordered:
            review = "not recorded"
            if entry.recorded:
                review = "recorded, cancel {}, review {}".format(
                    "confirmed" if entry.cancel_confirmed else "NOT confirmed",
                    "resolved" if entry.resolved else "open",
                )
            measured = (
                f"{entry.outcome}: status={entry.status} "
                f"cancel_at_period_end={entry.cancel_at_period_end} "
                f"period_end={entry.current_period_end}"
                if entry.outcome == services.MEASURED
                else f"{entry.outcome}{': ' + entry.error if entry.error else ''}"
            )
            self.stdout.write(
                f"user {entry.user_id or '?'}  subscription {entry.subscription_id}  "
                f"(row names {entry.kept_subscription_id or 'nothing'})\n"
                f"    why: {', '.join(entry.reasons)}\n"
                f"    provider: {measured}\n"
                f"    ledger: {entry.ledger_rows} row(s), "
                f"{entry.ledger_amount_cents} minor units booked\n"
                f"    review: {review}"
            )
        for event in events:
            self.stdout.write(
                f"unprocessed event {event['stripe_event_id']} "
                f"({event['event_type']}, received {event['received_at']}): "
                f"{event['error']}"
            )
        self.stdout.write(
            f"checked {summary['users']} users, {summary['candidates']} candidates, "
            f"{summary['live_orphans']} live orphans, {summary['renewing']} renewing"
            + ("" if summary["measured"] else "  (offline: nothing measured)")
        )
