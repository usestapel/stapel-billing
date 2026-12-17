"""Plan checkouts racing on a real PostgreSQL, two connections each.

Two or eight requests of one user serialise on the subscription row lock;
the first takes the lease and the rest are refused, so the provider is
asked once, with ``ATOMIC_REQUESTS`` off or on. A row
lock held elsewhere longer than ``PAYMENT_CLAIM_LOCK_TIMEOUT_MS`` makes the
request lose its lock wait twice: 409, nothing written, nobody asked. The
lock-order recorder (tests/lock_order.py) watches every transaction.
"""
import os
import threading
import time

import pytest
from django.db import connection, connections, transaction
from rest_framework.test import APIClient

from stapel_billing.models import ProviderGrant, Subscription

from .test_plan_checkout import (  # noqa: F401 — the autouse provider
    CHECKOUT_URL,
    LEASE,
    LOCAL,
    REFUSED,
    SESSION,
    STATE,
    provider,
)

needs_postgres = pytest.mark.skipif(
    not os.environ.get("STAPEL_TEST_DATABASE_URL"),
    reason="needs a real Postgres: set STAPEL_TEST_DATABASE_URL",
)


def _run_together(fns, timeout=30):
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


def _buyer(user):
    def post():
        client = APIClient()
        client.force_authenticate(user=user)
        resp = client.post(CHECKOUT_URL, {"plan": "pro"}, format="json")
        return resp.status_code, resp.json()
    return post


@needs_postgres
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("first_purchase", [True, False])
def test_two_concurrent_plan_checkouts_ask_the_provider_once(django_user_model,
                                                              first_purchase):
    assert connection.vendor == "postgresql"
    user = django_user_model.objects.create_user(username="racer", password="x")
    if not first_purchase:
        Subscription.objects.create(user=user)
    # The winner is still inside the provider call when the loser looks.
    STATE.on_create = lambda: time.sleep(0.5)

    results, errors = _run_together([_buyer(user), _buyer(user)])

    assert errors == [None, None]
    assert len(STATE.creates) == 1
    statuses = sorted(status for status, _ in results)
    assert statuses == [200, 409]
    refused = next(body for status, body in results if status == 409)
    assert refused["localizable_error"] == REFUSED
    assert refused["params"]["reason"] == "checkout_in_progress"
    assert refused["params"]["resolution"] == "retry"
    won = next(body for status, body in results if status == 200)
    assert list(ProviderGrant.objects.filter(provider=LOCAL, scope=SESSION)
                .values_list("external_id", flat=True)) == [f"{user.pk}:{won['session_id']}"]
    assert not ProviderGrant.objects.filter(scope=LEASE).exists()
    assert Subscription.objects.filter(user=user).count() == 1


def _buyer_with_retry_after(user):
    def post():
        client = APIClient()
        client.force_authenticate(user=user)
        resp = client.post(CHECKOUT_URL, {"plan": "pro"}, format="json")
        return resp.status_code, resp.json(), resp.get("Retry-After")
    return post


@needs_postgres
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("buyers", [2, 8])
@pytest.mark.parametrize("atomic_requests", [False, True])
def test_concurrent_plan_checkouts_of_one_user_ask_the_provider_once(
    django_user_model, buyers, atomic_requests
):
    assert connection.vendor == "postgresql"
    before = {alias: connections[alias].settings_dict.get("ATOMIC_REQUESTS", False)
              for alias in connections}
    for alias in connections:
        connections[alias].settings_dict["ATOMIC_REQUESTS"] = atomic_requests
    try:
        user = django_user_model.objects.create_user(username=f"racer{buyers}", password="x")
        STATE.on_create = lambda: time.sleep(0.7)
        results, errors = _run_together([_buyer_with_retry_after(user)
                                         for _ in range(buyers)])
    finally:
        for alias, value in before.items():
            connections[alias].settings_dict["ATOMIC_REQUESTS"] = value

    assert errors == [None] * buyers
    assert len(STATE.creates) == 1
    assert not STATE.creates[0]["in_transaction"]
    assert sorted(status for status, _, _ in results) == [200] + [409] * (buyers - 1), results
    for status, body, retry_after in results:
        if status == 409:
            assert body["localizable_error"] == REFUSED
            assert body["params"]["reason"] == "checkout_in_progress"
            assert body["params"]["resolution"] == "retry"
            assert int(retry_after) >= 1
        else:
            assert retry_after is None
    assert not ProviderGrant.objects.filter(provider=LOCAL, scope=LEASE).exists()
    assert ProviderGrant.objects.filter(provider=LOCAL, scope=SESSION).count() == 1
    assert Subscription.objects.filter(user=user).count() == 1


@needs_postgres
@pytest.mark.django_db(transaction=True)
def test_a_failed_create_gives_the_lease_back_for_the_next_request(django_user_model):
    assert connection.vendor == "postgresql"
    user = django_user_model.objects.create_user(username="failed-create", password="x")

    def provider_error():
        raise RuntimeError("provider answered 500")

    STATE.on_create = provider_error
    client = APIClient(raise_request_exception=False)
    client.force_authenticate(user=user)
    assert client.post(CHECKOUT_URL, {"plan": "pro"}, format="json").status_code >= 500
    assert not ProviderGrant.objects.filter(provider=LOCAL, scope=LEASE).exists()

    STATE.on_create = None
    assert client.post(CHECKOUT_URL, {"plan": "pro"}, format="json").status_code == 200
    assert len(STATE.creates) == 2


@needs_postgres
@pytest.mark.django_db(transaction=True)
def test_a_row_lock_held_past_the_lock_timeout_answers_409_and_writes_nothing(
    django_user_model,
):
    assert connection.vendor == "postgresql"
    user = django_user_model.objects.create_user(username="blocked", password="x")
    sub = Subscription.objects.create(user=user)
    locked, release = threading.Event(), threading.Event()

    def hold_the_row():
        try:
            with transaction.atomic():
                list(Subscription.objects.select_for_update().filter(pk=sub.pk))
                locked.set()
                release.wait(20)
        finally:
            connections.close_all()

    holder = threading.Thread(target=hold_the_row)
    holder.start()
    try:
        assert locked.wait(10)
        status, body = _buyer(user)()
    finally:
        release.set()
        holder.join(20)

    assert status == 409
    assert body["localizable_error"] == REFUSED
    assert body["params"]["reason"] == "checkout_in_progress"
    assert STATE.creates == [] and STATE.expires == []
    assert not ProviderGrant.objects.exists()
