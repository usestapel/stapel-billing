"""Two deliveries of one duplicate's checkout, racing on a real PostgreSQL.

The provider describes one completed session in more than one event; both
pass the event-level idempotency. The buyer's row lock and the session
claim serialise them: one grant, one review row, one fact. The lock-order
recorder (tests/lock_order.py) watches both transactions.
"""
import json
import os
import threading

import pytest
from django.db import connection, connections
from django.test import Client

from stapel_billing.models import (
    ProviderGrant,
    StripeWebhookEvent,
    Subscription,
    Transaction,
    Wallet,
)
from stapel_core.comm import action_registry

from .stripe_ids import sid
from .test_duplicate_subscriptions import (  # noqa: F401 — the autouse provider
    A,
    B,
    B_END,
    LOCAL,
    DUP,
    T,
    checkout,
    provider,
    provider_subscription,
    two_renewing,
)
from .test_webhooks import WEBHOOK_URL

C = sid("sub", "dup-c")
CUS_C = sid("cus", "dup-c")

needs_postgres = pytest.mark.skipif(
    not os.environ.get("STAPEL_TEST_DATABASE_URL"),
    reason="needs a real Postgres: set STAPEL_TEST_DATABASE_URL",
)


def _run_together(fns, timeout=20):
    barrier = threading.Barrier(len(fns))
    results, errors = [None] * len(fns), [None] * len(fns)

    def runner(i, fn):
        try:
            barrier.wait(timeout=timeout)
            results[i] = fn()
        except Exception as exc:  # noqa: BLE001 — reported by the caller
            errors[i] = exc
        finally:
            connections.close_all()

    threads = [threading.Thread(target=runner, args=(i, fn)) for i, fn in enumerate(fns)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout)
    assert not any(t.is_alive() for t in threads), "a worker hung"
    return results, errors


@needs_postgres
@pytest.mark.django_db(transaction=True)
def test_two_deliveries_of_one_duplicate_checkout_grant_once(django_user_model):
    assert connection.vendor == "postgresql"
    user = django_user_model.objects.create_user(username="racer", password="x")
    two_renewing(user, row_plan="pro")
    first = checkout(user, seed="race", plan="team")
    second = json.loads(json.dumps(first))
    second["id"] = sid("evt", "checkout:race:second")
    detected = []
    action_registry.subscribe("subscription.duplicate_detected", detected.append)

    def deliver(event):
        def post():
            return Client().post(
                WEBHOOK_URL, data=json.dumps(event), content_type="application/json",
                HTTP_STRIPE_SIGNATURE="good",
            ).status_code
        return post

    try:
        results, errors = _run_together([deliver(first), deliver(second)])
    finally:
        handlers = action_registry._subscribers.get("subscription.duplicate_detected", [])
        if detected.append in handlers:
            handlers.remove(detected.append)

    assert errors == [None, None] and results == [200, 200]
    assert Transaction.objects.filter(wallet__user=user).count() == 1
    assert Wallet.objects.get(user=user).balance == 600
    assert list(
        ProviderGrant.objects.filter(provider=LOCAL, scope=DUP).values_list("external_id", flat=True)
    ) == [A]
    assert len(detected) == 1
    assert Subscription.objects.get(user=user).stripe_subscription_id == B


def _deliver(event):
    return Client().post(
        WEBHOOK_URL, data=json.dumps(event), content_type="application/json",
        HTTP_STRIPE_SIGNATURE="good",
    ).status_code


@needs_postgres
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("round_", range(5))
def test_two_different_sessions_racing_over_one_row_end_consistent(django_user_model, round_):
    """A, B and C renew for one user; B and C are paid at once. After the
    provider redelivers what failed: both purchases granted, one row, two
    recorded losers, the kept one not among them."""
    assert connection.vendor == "postgresql"
    user = django_user_model.objects.create_user(username=f"racer-{round_}", password="x")
    two_renewing(user, row_plan="pro")
    provider_subscription(C, customer=CUS_C, created=T + 5, start=T, end=B_END)
    for_b = checkout(user, seed=f"race-b-{round_}", plan="team")
    for_c = checkout(user, seed=f"race-c-{round_}", plan="team", sub_id=C, customer=CUS_C)

    results, errors = _run_together([lambda: _deliver(for_b), lambda: _deliver(for_c)])

    assert errors == [None, None] and set(results) <= {200, 500}, (results, errors)
    for event in (for_b, for_c):
        if StripeWebhookEvent.objects.get(stripe_event_id=event["id"]).processed_at is None:
            assert _deliver(event) == 200
    assert Transaction.objects.filter(wallet__user=user).count() == 2
    losers = sorted(
        ProviderGrant.objects.filter(provider=LOCAL, scope=DUP).values_list("external_id", flat=True)
    )
    kept = Subscription.objects.get(user=user).stripe_subscription_id
    assert len(losers) == 2 and kept not in losers and set(losers) | {kept} == {A, B, C}
