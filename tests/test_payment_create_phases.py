"""``create_payment`` in three phases: no lock is held while the provider answers.

Phase 1 writes the payment as an intent (``created`` with no
``provider_ref``) and commits; phase 2 asks the provider with no transaction
open, its idempotence key being the payment id; phase 3 records the answer
under the payment's row lock only, through the same state machine a
callback uses. A second caller with the same key reads the row instead of
asking the provider again, and the polling job heals an intent whose
creator died.

The lock tests need a real server (``STAPEL_TEST_DATABASE_URL``, the CI
``postgres`` job): SQLite has neither row locks nor concurrent writers.
"""

import json
import logging
import os
import threading
import time
from datetime import timedelta

import pytest
from django.contrib.auth import get_user_model
from django.db import connection, connections, transaction
from django.utils import timezone
from rest_framework.test import APIClient

from stapel_billing import payments
from stapel_billing.models import Payment, PaymentProviderEvent
from stapel_billing.tests import payment_host as host
from stapel_billing.tests.fake_provider import SIGNATURE_HEADER, SIGNATURE_OK, STATE, FakeProvider

BASE = "/billing/api/v1/payments"
CALLBACK_IP = "192.0.2.10"
#: How long the stubbed provider keeps a create call open.
BLOCK_SECONDS = 3.0

needs_postgres = pytest.mark.skipif(
    not os.environ.get("STAPEL_TEST_DATABASE_URL"),
    reason="needs a real Postgres: set STAPEL_TEST_DATABASE_URL",
)

_SEEN: list = []
_SUBSCRIBED = False


def _subscribe():
    global _SUBSCRIBED
    if _SUBSCRIBED:
        return
    from stapel_core.comm import subscribe_action

    for name in ("payment.completed", "payment.failed", "payment.needs_review", "payment.refunded"):
        subscribe_action(name, lambda e, n=name: _SEEN.append((n, e.payload)))
    _SUBSCRIBED = True


@pytest.fixture
def events():
    _subscribe()
    _SEEN.clear()
    return _SEEN


def _ref_events(seen):
    return [(n, p) for n, p in seen if p.get("payment_id")]


@pytest.fixture
def setup(settings):
    host.reset()
    settings.STAPEL_BILLING = host.billing_settings(settings.STAPEL_BILLING)
    settings.STAPEL_POSTURE = host.PROTOTYPE
    STATE.reset()
    return settings


def _items(*keys):
    return [{"reference_type": host.REFERENCE_TYPE, "reference_key": k} for k in keys]


def _create(payer="u-1", keys=("inv-b",), key="k-1", **kw):
    return payments.create_payment(payer_id=payer, items=_items(*keys), method="sbp",
                                   idempotency_key=key, **kw)


def _callback(ref, payment_id=None):
    return payments.handle_callback(
        "fake", body=STATE.notification(ref, payment_id=payment_id),
        headers={SIGNATURE_HEADER: SIGNATURE_OK}, source_ip=CALLBACK_IP,
    )


def _invoice_b(key="inv-b", amount=450000):
    host.add_invoice(key, scope=host.SCOPE_B, amount=amount)


class _Gate:
    """A provider create call that stays open until released (or N seconds)."""

    def __init__(self, monkeypatch, seconds=BLOCK_SECONDS, before=None, answer_first=False):
        self.entered = threading.Event()
        self.release = threading.Event()
        self.seconds = seconds
        self.before = before
        real = FakeProvider.create_payment
        gate = self

        def create_payment(provider, *, merchant, request):
            if gate.before is not None:
                gate.before()
            answer = real(provider, merchant=merchant, request=request) if answer_first else None
            gate.entered.set()
            gate.release.wait(gate.seconds)
            return answer or real(provider, merchant=merchant, request=request)

        monkeypatch.setattr(FakeProvider, "create_payment", create_payment)


def _in_thread(fn, results, name):
    def run():
        started = time.monotonic()
        try:
            results[name] = ("ok", fn(), time.monotonic() - started)
        except Exception as exc:  # noqa: BLE001 — reported to the test
            results[name] = ("error", exc, time.monotonic() - started)
        finally:
            connections.close_all()

    thread = threading.Thread(target=run, name=name)
    thread.start()
    return thread


def _api_client(username):
    user = get_user_model().objects.create_user(username=username, password="pw")
    client = APIClient()
    client.force_authenticate(user=user)
    return client, user


def _body(key, *keys):
    return {"items": _items(*(keys or ("inv-b",))), "method": "sbp", "idempotency_key": key}


@pytest.fixture
def atomic_requests(monkeypatch):
    """A host with ``ATOMIC_REQUESTS = True`` (every thread's connection reads
    the same settings dict)."""
    monkeypatch.setitem(connections["default"].settings_dict, "ATOMIC_REQUESTS", True)


def _assert_postgres():
    assert connection.vendor == "postgresql", (
        "STAPEL_TEST_DATABASE_URL is set but the suite is on "
        f"{connection.vendor} — the lock tests cannot pass on SQLite."
    )


# ─── The lock (Postgres) ──────────────────────────────────────────────


@needs_postgres
@pytest.mark.django_db(transaction=True)
def test_a_retry_with_the_same_key_does_not_wait_for_the_provider(setup, atomic_requests, monkeypatch):
    """A host with ATOMIC_REQUESTS: the payer's retry does not wait for the
    provider call (no transaction holds the ``(payer, idempotency_key)``
    index entry across it)."""
    _assert_postgres()
    _invoice_b()
    client, _ = _api_client("payer")
    gate = _Gate(monkeypatch)
    results = {}
    first = _in_thread(lambda: client.post(BASE, _body("idem-1"), format="json"), results, "first")
    assert gate.entered.wait(10), "the provider was never asked"
    second = _in_thread(lambda: client.post(BASE, _body("idem-1"), format="json"), results, "second")
    second.join(BLOCK_SECONDS + 10)
    gate.release.set()
    first.join(BLOCK_SECONDS + 10)

    kind, answer, waited = results["second"]
    assert kind == "ok", answer
    assert waited < BLOCK_SECONDS / 2, f"the retry waited {waited:.2f}s on the provider call"
    assert answer.status_code == 200, answer.content
    body = answer.json()
    # The first caller is still waiting on the provider: the answer is the
    # payment as it stands, an intent with nothing to open yet.
    assert body["status"] == "created" and body["confirmation"] is None
    assert results["first"][1].status_code == 201
    assert results["first"][1].json()["id"] == body["id"]
    assert len(STATE.ops("create")) == 1


@needs_postgres
@pytest.mark.django_db(transaction=True)
def test_a_callback_during_the_provider_call_finds_the_payment(setup, atomic_requests, monkeypatch, events):
    """The intent is committed before the provider is asked, so a callback
    that overtakes the create's answer settles the payment instead of being
    acknowledged as ``unmatched`` and dropped."""
    _assert_postgres()
    _invoice_b()
    client, _ = _api_client("payer")
    gate = _Gate(monkeypatch)
    results = {}
    first = _in_thread(lambda: client.post(BASE, _body("idem-cb"), format="json"), results, "first")
    assert gate.entered.wait(10)
    payment_id = str(Payment.objects.values_list("id", flat=True).first() or "")
    # What the provider holds once the create reaches it: the object, paid,
    # carrying our id in its metadata.
    ref = STATE.add_object(account_id=host.SHOP_B, amount_minor=450000,
                           status="succeeded", payment_id=payment_id)
    STATE.by_key[("create", host.SHOP_B, payment_id)] = ref
    status, outcome = _callback(ref, payment_id=payment_id or "0" * 32)
    gate.release.set()
    first.join(BLOCK_SECONDS + 10)

    assert payment_id, "the payment row was not visible while the provider was asked"
    assert (status, outcome) == (200, "applied")
    payment = Payment.objects.get(pk=payment_id)
    assert payment.status == "succeeded" and payment.provider_ref == ref
    assert [n for n, _ in _ref_events(events)] == ["payment.completed"]
    assert results["first"][1].status_code == 201


@needs_postgres
@pytest.mark.django_db(transaction=True)
def test_eight_concurrent_creates_with_one_key_ask_the_provider_once(setup, monkeypatch):
    _assert_postgres()
    _invoice_b()
    gate = _Gate(monkeypatch, seconds=1.0)
    barrier = threading.Barrier(8)
    results = {}

    def create():
        barrier.wait(10)
        payment, created = _create(key="k-same")
        return str(payment.id), created, payment.status

    threads = [_in_thread(create, results, f"t{i}") for i in range(8)]
    for t in threads:
        t.join(30)
    gate.release.set()

    assert all(kind == "ok" for kind, _, _ in results.values()), results
    ids = {value[0] for _, value, _ in results.values()}
    assert len(ids) == 1
    assert sum(1 for _, value, _ in results.values() if value[1]) == 1
    assert len(STATE.ops("create")) == 1
    assert len(STATE.objects) == 1
    assert Payment.objects.count() == 1


@needs_postgres
@pytest.mark.django_db(transaction=True)
def test_a_callback_holding_the_row_during_phase_three_is_not_overwritten(setup, monkeypatch, events):
    """The callback settles the payment while the create's answer waits for
    the row lock; the create's older ``pending`` is then recorded as stale."""
    _assert_postgres()
    _invoice_b()
    locked = threading.Event()
    proceed = threading.Event()
    real_lock_peers = payments._lock_reference_peers

    def lock_peers_and_hold(payment_id):
        real_lock_peers(payment_id)
        if threading.current_thread().name == "callback":
            locked.set()
            proceed.wait(10)

    monkeypatch.setattr(payments, "_lock_reference_peers", lock_peers_and_hold)
    holder = {}

    def provider_reached():
        payment_id = str(Payment.objects.values_list("id", flat=True).get())
        ref = STATE.add_object(account_id=host.SHOP_B, amount_minor=450000,
                               status="pending", payment_id=payment_id)
        STATE.by_key[("create", host.SHOP_B, payment_id)] = ref
        holder.update(ref=ref, payment_id=payment_id)

    gate = _Gate(monkeypatch, seconds=10, before=provider_reached, answer_first=True)
    results = {}
    creator = _in_thread(lambda: _create(key="k-p3"), results, "create")
    assert gate.entered.wait(10)
    # The payer pays; the provider's callback arrives and takes the row.
    STATE.set_status(holder["ref"], "succeeded")
    callback = _in_thread(lambda: _callback(holder["ref"], holder["payment_id"]),
                          results, "callback")
    assert locked.wait(10)
    gate.release.set()          # the create's (older, pending) answer arrives now
    time.sleep(0.5)             # ... and queues on the row lock
    proceed.set()
    callback.join(15)
    creator.join(15)

    assert results["callback"][1] == (200, "applied")
    payment, created = results["create"][1]
    assert created is True
    payment = Payment.objects.get(pk=holder["payment_id"])
    assert payment.status == "succeeded" and payment.provider_ref == holder["ref"]
    changes = list(payment.status_changes.values_list("from_status", "to_status", "applied",
                                                      "reason", "source"))
    assert ("succeeded", "pending", False, "stale", "create") in changes
    assert [n for n, _ in _ref_events(events)] == ["payment.completed"]


# ─── No provider call inside a caller's transaction ──────────────────


@pytest.mark.django_db(transaction=True)
def test_create_refuses_to_run_inside_a_callers_transaction(setup):
    _invoice_b()
    with pytest.raises(payments.ProviderCallInTransaction):
        with transaction.atomic():
            _create(key="k-tx")
    assert STATE.ops("create") == []
    assert Payment.objects.count() == 0


@pytest.mark.django_db(transaction=True)
def test_refund_refuses_to_run_inside_a_callers_transaction(setup):
    _invoice_b()
    payment, _ = _create(key="k-tx-r")
    STATE.set_status(payment.provider_ref, "succeeded")
    _callback(payment.provider_ref)
    with pytest.raises(payments.ProviderCallInTransaction):
        with transaction.atomic():
            payments.refund_payment(payment.id, idempotency_key="r-1")
    assert STATE.ops("refund") == []


@pytest.mark.django_db(transaction=True)
def test_refresh_and_callback_refuse_to_run_inside_a_callers_transaction(setup):
    _invoice_b()
    STATE.fail_next = ["transport"]
    with pytest.raises(payments.PaymentError):
        _create(key="k-tx-f")
    intent = Payment.objects.get()
    Payment.objects.filter(pk=intent.pk).update(next_check_at=timezone.now())
    with pytest.raises(payments.ProviderCallInTransaction) as refused:
        with transaction.atomic():
            payments.refresh_payment(Payment.objects.get(pk=intent.pk))
    assert "non_atomic_requests" in str(refused.value) and "on_commit" in str(refused.value)
    with pytest.raises(payments.ProviderCallInTransaction):
        with transaction.atomic():
            _callback("", payment_id=str(intent.pk))
    assert len(STATE.ops("create")) == 1 and STATE.ops("fetch") == []
    # The library's own callers run outside a transaction: the polling task
    # and the detail view under ATOMIC_REQUESTS reach the provider.
    from stapel_billing import tasks

    assert tasks.poll_payments()["changed"] == 1
    assert len(STATE.ops("create")) == 2


@pytest.mark.django_db(transaction=True)
def test_a_refund_refresh_and_a_capture_refuse_a_callers_transaction(setup):
    from stapel_billing.models import PaymentRefund

    _invoice_b()
    payment, _ = _create(key="k-tx-rr")
    STATE.set_status(payment.provider_ref, "succeeded")
    _callback(payment.provider_ref)
    STATE.refund_status = "pending"
    refund = payments.refund_payment(payment.id, idempotency_key="r-rr", amount_minor=1000)
    STATE.set_refund(refund.provider_ref, "succeeded")
    with pytest.raises(payments.ProviderCallInTransaction):
        with transaction.atomic():
            payments.refresh_refund(PaymentRefund.objects.get(pk=refund.pk))
    assert STATE.ops("fetch_refund") == []

    _invoice_b("inv-held")
    held, _ = _create(key="k-tx-held", payer="u-held", keys=("inv-held",))
    STATE.set_status(held.provider_ref, "pending", held=True)
    snapshot = FakeProvider()._snapshot(held.provider_ref)
    with pytest.raises(payments.ProviderCallInTransaction):
        with transaction.atomic():
            payments.apply_snapshot(held.pk, snapshot, source="poll")
    assert STATE.ops("capture") == []
    assert payments.apply_snapshot(held.pk, snapshot, source="poll") == "applied"
    assert len(STATE.ops("capture")) == 1


@pytest.mark.django_db(transaction=True)
def test_the_refresh_view_reaches_the_provider_under_atomic_requests(setup, atomic_requests):
    _invoice_b()
    conf = dict(setup.STAPEL_BILLING)
    conf["PAYMENT_REFRESH_MIN_SECONDS"] = 0
    setup.STAPEL_BILLING = conf
    client, user = _api_client("payer-v")
    payment, _ = _create(payer=str(user.pk), key="k-tx-v")
    STATE.set_status(payment.provider_ref, "succeeded")
    assert client.get(f"{BASE}/{payment.pk}?refresh=true").json()["status"] == "succeeded"
    assert len(STATE.ops("fetch")) == 1


def test_payment_views_that_reach_the_provider_opt_out_of_atomic_requests():
    from django.urls import resolve

    for path in (BASE, f"{BASE}/00000000-0000-0000-0000-000000000001",
                 f"{BASE}/00000000-0000-0000-0000-000000000001/refund",
                 f"{BASE}/00000000-0000-0000-0000-000000000001/mock",
                 f"{BASE}/callbacks/fake", f"{BASE}/mock/some-ref"):
        func = resolve(path).func
        assert getattr(func, "_non_atomic_requests", set()) >= {"default"}, path


# ─── Failure between and inside the phases ───────────────────────────


@pytest.mark.django_db
def test_a_provider_timeout_leaves_an_intent_and_the_same_error(setup):
    _invoice_b()
    STATE.fail_next = ["lost"]           # the provider acted; its answer was lost
    with pytest.raises(payments.PaymentError) as err:
        _create(key="k-to")
    assert (err.value.status, err.value.key) == (502, "error.502.payment_provider_unavailable")
    payment = Payment.objects.get()
    assert payment.status == "created" and payment.provider_ref == ""
    assert payment.last_error
    # The replay does not wait for the polling job: it asks again, with the
    # same key, and learns the provider object the lost answer described.
    again, created = _create(key="k-to")
    assert created is False and again.id == payment.id
    assert again.status == "pending" and again.provider_ref
    assert len(STATE.objects) == 1
    assert {c["key"] for c in STATE.ops("create")} == {str(payment.id)}


@pytest.mark.django_db
def test_a_refusal_fails_the_intent_and_a_replay_returns_it(setup, events):
    _invoice_b()
    STATE.fail_next = ["reject"]
    payment, created = _create(key="k-rej")
    assert created is True and payment.status == "failed"
    assert payment.status_reason == "provider_rejected:invalid_request"
    again, created = _create(key="k-rej")
    assert created is False and again.id == payment.id and again.status == "failed"
    assert len(STATE.ops("create")) == 1
    assert [n for n, _ in _ref_events(events)] == ["payment.failed"]


def _crash_in_phase_three(monkeypatch):
    real = payments.apply_snapshot

    def crash(payment_id, snapshot, *, source, merchant=None):
        if source == payments.SOURCE_CREATE:
            raise SystemExit("worker killed between the provider answer and phase 3")
        return real(payment_id, snapshot, source=source, merchant=merchant)

    monkeypatch.setattr(payments, "apply_snapshot", crash)


def _age(payment, **delta):
    Payment.objects.filter(pk=payment.pk).update(
        created_at=timezone.now() - timedelta(**delta),
        next_check_at=timezone.now() - timedelta(seconds=1),
    )


@pytest.mark.django_db
def test_a_crash_after_the_provider_acted_is_healed_by_the_poll(setup, monkeypatch, events):
    _invoice_b()
    _crash_in_phase_three(monkeypatch)
    with pytest.raises(SystemExit):
        _create(key="k-crash")
    monkeypatch.undo()
    payment = Payment.objects.get()
    assert payment.status == "created" and payment.provider_ref == ""
    (ref,) = STATE.objects
    STATE.set_status(ref, "succeeded")

    # Inside the lease the replay answers with the intent, asking nobody.
    replay, created = _create(key="k-crash")
    assert created is False and replay.status == "created"
    assert len(STATE.ops("create")) == 1

    _age(payment, minutes=5)
    report = payments.poll_payments()
    assert report["changed"] == 1
    payment.refresh_from_db()
    assert payment.status == "succeeded" and payment.provider_ref == ref
    assert len(STATE.objects) == 1
    assert {c["key"] for c in STATE.ops("create")} == {str(payment.id)}
    assert [n for n, _ in _ref_events(events)] == ["payment.completed"]
    replay, created = _create(key="k-crash")
    assert created is False and replay.status == "succeeded"


@pytest.mark.django_db
def test_an_intent_the_provider_never_confirmed_expires_at_the_bound(setup, monkeypatch, events):
    _invoice_b()
    monkeypatch.setattr(FakeProvider, "create_payment",
                        lambda *a, **k: (_ for _ in ()).throw(SystemExit("killed before the call")))
    with pytest.raises(SystemExit):
        _create(key="k-never")
    monkeypatch.undo()
    payment = Payment.objects.get()
    assert payment.status == "created" and STATE.objects == {}

    _age(payment, hours=24)
    payments.poll_payments()
    payment.refresh_from_db()
    assert payment.status == "expired"
    assert payment.status_reason == payments.REASON_PROVIDER_UNCONFIRMED
    assert payment.next_check_at is None
    # Past the provider's idempotence window nothing is re-sent.
    assert STATE.ops("create") == []
    assert [(n, p["reason"]) for n, p in _ref_events(events)] == [
        ("payment.failed", payments.REASON_PROVIDER_UNCONFIRMED)]
    replay, created = _create(key="k-never")
    assert created is False and replay.status == "expired"


@pytest.mark.django_db
def test_an_expired_intent_still_takes_a_late_provider_success(setup, monkeypatch, events):
    """The provider did act (its answer was lost) and the payer paid after
    the bound: the callback still finds the payment by its id, and the
    contradiction goes to review, never silently."""
    _invoice_b()
    _crash_in_phase_three(monkeypatch)
    with pytest.raises(SystemExit):
        _create(key="k-late")
    monkeypatch.undo()
    payment = Payment.objects.get()
    (ref,) = STATE.objects
    _age(payment, hours=24)
    payments.poll_payments()
    payment.refresh_from_db()
    assert payment.status == "expired"
    STATE.set_status(ref, "succeeded")
    assert _callback(ref, payment_id=str(payment.id)) == (200, "review")
    payment.refresh_from_db()
    assert payment.status == "succeeded" and payment.needs_review
    assert payment.review_reason == "late_success"


@pytest.mark.django_db
def test_the_expiry_waits_for_a_submit_in_flight(setup, monkeypatch, events):
    """The bound passes while a replay's provider call is in flight and the
    payer's app asks for a refresh: the expiry needs the lease, so it waits,
    and the provider object is not orphaned on an expired row."""
    _invoice_b()
    STATE.fail_next = ["transport"]
    with pytest.raises(payments.PaymentError):
        _create(key="k-race")
    payment = Payment.objects.get()
    bound = payments._intent_bound()
    Payment.objects.filter(pk=payment.pk).update(created_at=timezone.now() - bound + timedelta(seconds=1))
    real = FakeProvider.create_payment
    racer = {}

    def slow_create(provider, *, merchant, request):
        Payment.objects.filter(pk=payment.pk).update(
            created_at=timezone.now() - bound - timedelta(seconds=2))
        racer["outcome"] = payments.refresh_payment(Payment.objects.get(pk=payment.pk))
        return real(provider, merchant=merchant, request=request)

    monkeypatch.setattr(FakeProvider, "create_payment", slow_create)
    _create(key="k-race")
    monkeypatch.undo()
    payment.refresh_from_db()
    assert racer["outcome"] == "in_progress"
    assert payment.status == "pending" and payment.provider_ref
    assert payment.next_check_at is not None
    assert [n for n, _ in _ref_events(events)] == []
    STATE.set_status(payment.provider_ref, "succeeded")
    Payment.objects.filter(pk=payment.pk).update(next_check_at=timezone.now() - timedelta(seconds=1))
    assert payments.poll_payments()["due"] == 1
    payment.refresh_from_db()
    assert payment.status == "succeeded" and not payment.needs_review
    assert [n for n, _ in _ref_events(events)] == ["payment.completed"]


@pytest.mark.django_db
def test_a_late_object_on_an_expired_intent_is_reviewed_and_measured_to_the_end(
        setup, monkeypatch, events):
    _invoice_b()
    _crash_in_phase_three(monkeypatch)
    with pytest.raises(SystemExit):
        _create(key="k-late-open")
    monkeypatch.undo()
    payment = Payment.objects.get()
    (ref,) = STATE.objects
    _age(payment, hours=24)
    payments.poll_payments()
    payment.refresh_from_db()
    assert payment.status == "expired" and payment.next_check_at is None

    # The provider object turns up, still open: review, and keep measuring.
    assert _callback(ref, payment_id=str(payment.id)) == (200, "review")
    payment.refresh_from_db()
    assert (payment.status, payment.provider_ref, payment.needs_review, payment.review_reason) == (
        "expired", ref, True, "late_submit")
    assert payment.next_check_at is not None
    Payment.objects.filter(pk=payment.pk).update(next_check_at=timezone.now() - timedelta(seconds=1))
    assert payments.poll_payments()["due"] == 1
    payment.refresh_from_db()
    assert payment.status == "expired" and payment.next_check_at is not None

    # The payer paid it: the status follows the money, a person is told again.
    STATE.set_status(ref, "succeeded")
    Payment.objects.filter(pk=payment.pk).update(next_check_at=timezone.now() - timedelta(seconds=1))
    payments.poll_payments()
    payment.refresh_from_db()
    assert (payment.status, payment.review_reason, payment.next_check_at) == (
        "succeeded", "late_success", None)
    assert [(n, p.get("review_reason")) for n, p in _ref_events(events)] == [
        ("payment.failed", None), ("payment.needs_review", "late_submit"),
        ("payment.needs_review", "late_success")]
    assert payments.poll_payments()["due"] == 0


@pytest.mark.django_db
def test_a_late_object_that_ends_unpaid_leaves_the_polling_set(setup, monkeypatch, events):
    _invoice_b()
    _crash_in_phase_three(monkeypatch)
    with pytest.raises(SystemExit):
        _create(key="k-late-end")
    monkeypatch.undo()
    payment = Payment.objects.get()
    (ref,) = STATE.objects
    _age(payment, hours=24)
    payments.poll_payments()
    _callback(ref, payment_id=str(payment.id))
    STATE.set_status(ref, "cancelled")
    Payment.objects.filter(pk=payment.pk).update(next_check_at=timezone.now() - timedelta(seconds=1))
    payments.poll_payments()
    payment.refresh_from_db()
    assert (payment.status, payment.review_reason, payment.next_check_at) == (
        "expired", "late_submit", None)
    assert payments.poll_payments()["due"] == 0


def _late_row(monkeypatch, settings, key):
    conf = dict(settings.STAPEL_BILLING)
    conf["PAYMENT_POLL_GIVE_UP_SECONDS"] = 3600
    settings.STAPEL_BILLING = conf
    _invoice_b()
    _crash_in_phase_three(monkeypatch)
    with pytest.raises(SystemExit):
        _create(key=key)
    monkeypatch.undo()
    payment = Payment.objects.get()
    (ref,) = STATE.objects
    _age(payment, hours=2)
    payments.poll_payments()
    assert _callback(ref, payment_id=str(payment.id)) == (200, "review")
    return payment, ref


def _poll_due(payment, **shift):
    Payment.objects.filter(pk=payment.pk).update(next_check_at=timezone.now() - timedelta(seconds=1))
    if shift:
        from stapel_billing.models import PaymentStatusChange

        PaymentStatusChange.objects.filter(payment=payment, reason="late_submit").update(
            created_at=timezone.now() - timedelta(**shift))
    return payments.poll_payments()


@pytest.mark.django_db
def test_a_late_object_final_before_the_horizon_ends_the_polling(setup, monkeypatch, settings):
    payment, ref = _late_row(monkeypatch, settings, "k-late-final")
    assert _poll_due(payment, minutes=30)["checked"] == 1
    STATE.set_status(ref, "cancelled")
    _poll_due(payment, minutes=40)
    payment.refresh_from_db()
    assert (payment.status, payment.next_check_at, payment.last_error) == ("expired", None, "")
    assert payment.review_reason == "late_submit"


@pytest.mark.django_db
def test_a_late_object_is_polled_no_longer_than_the_horizon(setup, monkeypatch, settings, caplog):
    """Counted from when the object turned up, not from creation (the row
    is already older than the horizon), and a failing fetch obeys it too."""
    payment, ref = _late_row(monkeypatch, settings, "k-late-bound")
    settings.STAPEL_BILLING = {**settings.STAPEL_BILLING, "PAYMENT_POLL_TAIL_SECONDS": 0}
    assert _poll_due(payment, minutes=59)["checked"] == 1
    payment.refresh_from_db()
    assert payment.next_check_at is not None
    STATE.fail_next = ["transport"]
    assert _poll_due(payment, minutes=61)["unavailable"] == 1
    payment.refresh_from_db()
    assert (payment.status, payment.next_check_at) == ("expired", None)
    assert payment.last_error.startswith("fetch:")      # the transport failure, not a marker
    assert payment.poll_gave_up_at is not None
    assert (payment.needs_review, payment.review_reason) == (True, "poll_gave_up")
    assert payment.status_changes.filter(reason="late_submit").exists()
    assert payments.poll_payments()["due"] == 0


@pytest.mark.django_db
def test_a_late_object_still_open_at_the_horizon_stops_with_the_marker(setup, monkeypatch, settings):
    payment, ref = _late_row(monkeypatch, settings, "k-late-open")
    settings.STAPEL_BILLING = {**settings.STAPEL_BILLING, "PAYMENT_POLL_TAIL_SECONDS": 0}
    _poll_due(payment, minutes=61)
    payment.refresh_from_db()
    assert (payment.next_check_at, payment.last_error) == (None, "")
    assert payment.poll_gave_up_at is not None and payment.review_reason == "poll_gave_up"
    assert len(STATE.ops("fetch")) == 2


@pytest.mark.django_db(transaction=True)
def test_the_poll_refuses_once_inside_a_callers_transaction(setup):
    _invoice_b()
    payment, _ = _create(key="k-poll-tx")
    STATE.set_status(payment.provider_ref, "succeeded")
    Payment.objects.filter(pk=payment.pk).update(next_check_at=timezone.now() - timedelta(seconds=1))
    from stapel_billing import tasks

    with pytest.raises(payments.ProviderCallInTransaction):
        with transaction.atomic():
            tasks.poll_payments()
    assert STATE.ops("fetch") == []
    assert tasks.poll_payments()["changed"] == 1


@pytest.mark.django_db
def test_one_wrong_resolver_answer_leaves_every_payment_healthy(setup, events):
    """A bad deploy answers another desk for one poll run, fixed before the
    next: nothing is asked meanwhile, nothing is parked, no fact is sent."""
    conf = dict(setup.STAPEL_BILLING)
    table = dict(conf["MERCHANTS"])
    table[host.SCOPE_B] = {**table[host.SCOPE_B], "desk_ref": "desk-1"}
    conf["MERCHANTS"] = table
    setup.STAPEL_BILLING = conf
    for i in range(6):
        _invoice_b(f"inv-{i}")
        _create(payer=f"u-{i}", keys=(f"inv-{i}",), key=f"k-flap-{i}")
    STATE.fail_next = ["transport"]
    _invoice_b("inv-x")
    with pytest.raises(payments.PaymentError):
        _create(payer="u-x", keys=("inv-x",), key="k-flap-x")
    Payment.objects.update(next_check_at=timezone.now() - timedelta(seconds=1))
    calls = len(STATE.calls)

    table[host.SCOPE_B] = {**table[host.SCOPE_B], "desk_ref": "desk-typo"}
    setup.STAPEL_BILLING = {**conf, "MERCHANTS": dict(table)}
    assert payments.poll_payments()["desk_changed"] == 7
    assert len(STATE.calls) == calls

    table[host.SCOPE_B] = {**table[host.SCOPE_B], "desk_ref": "desk-1"}
    setup.STAPEL_BILLING = {**conf, "MERCHANTS": dict(table)}
    Payment.objects.update(next_check_at=timezone.now() - timedelta(seconds=1))
    report = payments.poll_payments()
    assert report["due"] == 7 and report["desk_changed"] == 0
    assert Payment.objects.filter(needs_review=True).count() == 0
    assert Payment.objects.filter(desk_changed_at__isnull=False).count() == 0
    assert Payment.objects.filter(status="pending", next_check_at__isnull=False).count() == 7
    assert _ref_events(events) == []


@pytest.mark.django_db
def test_an_expiry_from_a_stale_read_spares_a_row_the_provider_answered(setup, monkeypatch):
    _invoice_b()
    _crash_in_phase_three(monkeypatch)
    with pytest.raises(SystemExit):
        _create(key="k-stale")
    monkeypatch.undo()
    stale = Payment.objects.get()
    (ref,) = STATE.objects
    STATE.set_status(ref, "created")
    _callback(ref, payment_id=str(stale.id))        # ties the object; still "created"
    _age(stale, hours=24)
    stale.created_at = Payment.objects.get(pk=stale.pk).created_at
    payments.refresh_payment(stale)                  # read before the callback landed
    row = Payment.objects.get(pk=stale.pk)
    assert (row.status, row.provider_ref) == ("created", ref)


@pytest.mark.django_db
def test_a_refusal_does_not_fail_a_payment_a_callback_already_opened(setup, monkeypatch, events):
    _invoice_b()
    real = FakeProvider.create_payment

    def answered_then_refused(provider, *, merchant, request):
        snapshot = real(provider, merchant=merchant, request=request)
        _callback(snapshot.provider_ref, payment_id=request.payment_id)
        raise payments.ProviderRejected("invalid_request", "refused")

    monkeypatch.setattr(FakeProvider, "create_payment", answered_then_refused)
    payment, _ = _create(key="k-open-rej")
    assert payment.status == "pending" and payment.provider_ref
    assert [n for n, _ in _ref_events(events)] == []


@pytest.mark.django_db
def test_the_poll_does_not_resubmit_an_intent_inside_its_lease(setup):
    _invoice_b()
    STATE.fail_next = ["transport"]
    with pytest.raises(payments.PaymentError):
        _create(key="k-lease")
    payment = Payment.objects.get()
    # Someone else has just taken the intent to the provider.
    Payment.objects.filter(pk=payment.pk).update(
        next_check_at=timezone.now() + timedelta(seconds=60))
    assert payments.refresh_payment(Payment.objects.get(pk=payment.pk)) == "in_progress"
    assert len(STATE.ops("create")) == 1


@pytest.mark.django_db
def test_no_secret_reaches_a_log_line_or_a_stored_error(setup, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    _invoice_b()
    STATE.fail_next = ["transport"]
    with pytest.raises(payments.PaymentError):
        _create(key="k-s1")
    _crash_in_phase_three(monkeypatch)
    _invoice_b("inv-c")
    with pytest.raises(SystemExit):
        _create(key="k-s2", keys=("inv-c",), payer="u-2")
    monkeypatch.undo()
    Payment.objects.update(created_at=timezone.now() - timedelta(minutes=5),
                           next_check_at=timezone.now() - timedelta(seconds=1))
    payments.poll_payments()
    stored = json.dumps([
        list(Payment.objects.values_list("last_error", "status_reason", "confirmation")),
        list(PaymentProviderEvent.objects.values_list("reason", "event_type")),
    ], default=str)
    text = "\n".join(r.getMessage() + (str(r.exc_info[1]) if r.exc_info else "")
                     for r in caplog.records)
    for secret in (host.SECRET_A, host.SECRET_B):
        assert secret not in text
        assert secret not in stored


# ─── The happy path's wire shape, pinned against 0.27.1 ──────────────

_UUIDISH = ("id", "payment_id", "provider_ref", "refund_id")
_STAMPS = ("created_at", "updated_at", "succeeded_at", "finished_at")


def _normalise(value, refs):
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if k in _UUIDISH and v:
                out[k] = "<id>"
            elif k in _STAMPS and v:
                out[k] = "<time>"
            elif k == "url" and isinstance(v, str):
                for ref in refs:
                    v = v.replace(ref, "<ref>")
                out[k] = v
            else:
                out[k] = _normalise(v, refs)
        return out
    if isinstance(value, list):
        return [_normalise(v, refs) for v in value]
    return value


#: The 0.27.1 answers for the same stubbed provider answers (captured from
#: the release's code). A change here is a contract change.
GOLDEN_CREATE = {
    "amount_minor": 450000, "confirmation": {"qr_payload": None, "type": "redirect",
                                              "url": "https://pay.example/checkout/<ref>"},
    "created_at": "<time>", "currency": "RUB", "finished_at": None, "id": "<id>",
    "items": [{"amount_minor": 450000, "description": "Invoice inv-b", "facets": {"unit": "12"},
               "reference_key": "inv-b", "reference_type": "acme.invoice"}],
    "method": "sbp", "needs_review": False, "payer_id": "<payer>", "provider": "fake",
    "provider_ref": "<id>", "refunded_minor": 0, "review_reason": "",
    "scope_key": host.SCOPE_B, "settlement_status": "pending", "simulated": False,
    "status": "pending", "status_reason": "", "succeeded_at": None, "test": False,
    "updated_at": "<time>",
}
GOLDEN_DETAIL = {
    **GOLDEN_CREATE, "confirmation": None, "finished_at": "<time>", "status": "succeeded",
    "succeeded_at": "<time>",
}
GOLDEN_COMPLETED = {
    "amount": "4500.00", "amount_cents": 450000, "amount_minor": 450000, "created_at": "<time>",
    "currency": "RUB",
    "items": [{"amount": "4500.00", "amount_minor": 450000, "description": "Invoice inv-b",
               "facets": {"unit": "12"}, "reference_key": "inv-b",
               "reference_type": "acme.invoice"}],
    "method": "sbp", "payment_id": "<id>", "provider": "fake", "provider_ref": "<id>",
    "reference_key": "inv-b", "reference_type": "acme.invoice", "scope_key": host.SCOPE_B,
    "simulated": False, "status": "succeeded", "test": False, "user_id": "<payer>",
}
GOLDEN_REFUNDED = {
    **GOLDEN_COMPLETED, "refund_amount_minor": 100000, "refund_id": "<id>",
    "refunded_minor": 100000,
}


def wire_shapes(client, payer_id):
    """Create, pay by callback, read, refund — every answer normalised."""
    created = client.post(BASE, _body("idem-golden"), format="json")
    assert created.status_code == 201, created.content
    ref = created.json()["provider_ref"]
    STATE.set_status(ref, "succeeded")
    _callback(ref)
    detail = client.get(f"{BASE}/{created.json()['id']}")
    payments.refund_payment(created.json()["id"], idempotency_key="golden-r",
                            amount_minor=100000)
    refs = [ref]

    def norm(body):
        body = _normalise(body, refs)
        for key in ("payer_id", "user_id"):
            if body.get(key) == payer_id:
                body[key] = "<payer>"
        return body

    return norm(created.json()), norm(detail.json()), refs, norm


#: Keys added since 0.27.1, and only these: the recipient snapshot and
#: ``funds_captured`` (true on every shape here but the pending create answer).
ADDED_SINCE_0271 = {"recipient_name": "Recipient B", "desk_ref": "", "funds_captured": True}


@pytest.mark.django_db
def test_the_happy_path_answers_and_facts_are_unchanged(setup, events):
    _invoice_b()
    client, user = _api_client("golden")
    created, detail, _, norm = wire_shapes(client, str(user.pk))
    facts = {n: norm(p) for n, p in _ref_events(events)}
    assert sorted(facts) == ["payment.completed", "payment.refunded"]
    for got, golden, captured in ((created, GOLDEN_CREATE, False), (detail, GOLDEN_DETAIL, True),
                                  (facts["payment.completed"], GOLDEN_COMPLETED, True),
                                  (facts["payment.refunded"], GOLDEN_REFUNDED, True)):
        assert set(got) - set(golden) == set(ADDED_SINCE_0271)
        assert got == {**golden, **ADDED_SINCE_0271, "funds_captured": captured}
