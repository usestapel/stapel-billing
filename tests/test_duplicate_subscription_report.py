"""``billing_report_duplicate_subscriptions``: read-only, local journal first."""
import json
from io import StringIO

import pytest
from django.core.management import call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext

from stapel_billing import services
from stapel_billing.models import (
    LotSource,
    ProviderGrant,
    StripeWebhookEvent,
    Subscription,
    TransactionType,
)

from .stripe_ids import sid
from .test_duplicate_subscriptions import (  # noqa: F401 — the autouse provider
    STATE,
    T,
    provider,
    provider_subscription,
)

OVERWRITTEN, KEPT = sid("sub", "rep-overwritten"), sid("sub", "rep-kept")
DETACHED, RECORDED = sid("sub", "rep-detached"), sid("sub", "rep-recorded")
HEALTHY = sid("sub", "rep-healthy")


def _ledger(user, sub_id, plan="pro"):
    services.credit(
        user=user, credits=300, type=TransactionType.SUBSCRIPTION_BONUS,
        source=LotSource.SUBSCRIPTION, amount_cents=1500,
        metadata={"plan": plan, "stripe_subscription_id": sub_id},
    )


@pytest.fixture
def journal(db, django_user_model):
    overwritten = django_user_model.objects.create_user(username="over", password="x")
    healthy = django_user_model.objects.create_user(username="healthy", password="x")
    loser_owner = django_user_model.objects.create_user(username="loser", password="x")

    # The 0.29.0 defect: the row was overwritten with the second subscription.
    Subscription.objects.create(user=overwritten, plan="team", stripe_subscription_id=KEPT)
    _ledger(overwritten, OVERWRITTEN)
    _ledger(overwritten, KEPT, plan="team")
    # A row a merge detached from its user, still naming its subscription.
    Subscription.objects.create(user=None, plan="pro", stripe_subscription_id=DETACHED)
    # A duplicate recorded from 0.29.1 on, cancel confirmed, review open.
    Subscription.objects.create(user=loser_owner, plan="team", stripe_subscription_id=KEPT + "x")
    _ledger(loser_owner, RECORDED)
    for scope in (ProviderGrant.SCOPE_DUPLICATE_SUBSCRIPTION,
                  ProviderGrant.SCOPE_DUPLICATE_SUBSCRIPTION_CANCELLED):
        ProviderGrant.objects.create(provider="local", scope=scope, external_id=RECORDED)
    # Nothing wrong here: the ledger names the row's own subscription.
    Subscription.objects.create(user=healthy, plan="pro", stripe_subscription_id=HEALTHY)
    _ledger(healthy, HEALTHY)

    StripeWebhookEvent.objects.create(
        stripe_event_id=sid("evt", "rep-failed"), event_type="checkout.session.completed",
        payload={}, error="SubscriptionNotMeasured: retried",
    )
    provider_subscription(OVERWRITTEN, customer=sid("cus", "o"), created=T)
    provider_subscription(RECORDED, customer=sid("cus", "r"), created=T,
                          cancel_at_period_end=True)
    return overwritten, loser_owner


def _run(*args):
    out = StringIO()
    call_command("billing_report_duplicate_subscriptions", *args, stdout=out)
    return out.getvalue()


def test_it_lists_exactly_the_harmed_rows_and_measures_them(journal):
    overwritten, loser_owner = journal

    report = json.loads(_run("--json"))

    by_id = {c["subscription_id"]: c for c in report["candidates"]}
    assert set(by_id) == {OVERWRITTEN, DETACHED, RECORDED}
    assert by_id[OVERWRITTEN]["reasons"] == ["ledger_names_another_subscription"]
    assert by_id[OVERWRITTEN]["user_id"] == str(overwritten.id)
    assert by_id[OVERWRITTEN]["kept_subscription_id"] == KEPT
    assert (by_id[OVERWRITTEN]["outcome"], by_id[OVERWRITTEN]["renewing"]) == ("measured", True)
    assert by_id[DETACHED]["reasons"] == ["detached_row"]
    assert by_id[DETACHED]["outcome"] == "missing"
    assert by_id[RECORDED]["recorded"] and by_id[RECORDED]["cancel_confirmed"]
    assert not by_id[RECORDED]["resolved"]
    assert by_id[RECORDED]["live"] and not by_id[RECORDED]["renewing"]
    assert [e["stripe_event_id"] for e in report["unprocessed_events"]] == [
        sid("evt", "rep-failed")
    ]
    assert report["read_only"] is True
    assert report["summary"] == {
        "users": 2, "candidates": 3, "live_orphans": 2, "renewing": 1,
        "unprocessed_events": 1, "measured": True,
    }
    assert STATE.ops("cancel") == []


def test_offline_asks_the_provider_nothing(journal):
    text = _run("--offline")
    assert STATE.calls == []
    assert "checked 2 users, 3 candidates, 0 live orphans, 0 renewing" in text
    assert "(offline: nothing measured)" in text


def test_it_writes_nothing(journal):
    with CaptureQueriesContext(connection) as queries:
        text = _run("--dry-run")
    assert text.startswith("read-only")
    writes = [
        q["sql"] for q in queries.captured_queries
        if q["sql"].lstrip().split(" ", 1)[0].upper() in {"INSERT", "UPDATE", "DELETE"}
    ]
    assert writes == []


@pytest.mark.django_db
def test_an_empty_journal_says_so():
    assert "checked 0 users, 0 candidates" in _run()
