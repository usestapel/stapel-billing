"""A transaction that loses a lock wait (Postgres picked it as a deadlock
victim, or its ``lock_timeout`` passed) is rolled back whole. Billing runs
it once more; a second loss is ``PaymentBusy``: a callback answers 503 (the
provider redelivers), the poll counts the row ``unavailable`` and asks it
again later, a create is refused ``409 payment_in_progress``. Nothing is
half-written and nothing answers 500.

The losses here are injected (the error Postgres raises, with its
SQLSTATE), so the paths run on SQLite too; the real cycles are in
``test_reference_claim.py`` (Postgres).
"""

import io

import pytest
from django.core.management import call_command
from django.db import OperationalError, connection, transaction

from stapel_billing import models, payments
from stapel_billing.models import Payment, PaymentProviderEvent, PaymentRefund
from stapel_billing.tests import payment_host as host
from stapel_billing.tests.fake_provider import SIGNATURE_HEADER, SIGNATURE_OK, STATE


@pytest.fixture
def setup(settings, db):
    host.reset()
    STATE.reset()
    settings.STAPEL_BILLING = host.billing_settings(settings.STAPEL_BILLING, provider_b="fake")
    settings.STAPEL_POSTURE = host.LIVE
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    return settings


def _lost(state="40P01"):
    """What Django raises when Postgres aborts a statement with *state*."""
    cause = type("PgError", (Exception,), {"sqlstate": state})("lock wait lost")
    exc = OperationalError("lock wait lost")
    exc.__cause__ = cause
    return exc


def _losing(monkeypatch, name, times, state="40P01"):
    """Make ``payments.<name>`` lose its lock wait the first *times* calls."""
    real = getattr(payments, name)
    calls = []

    def staged(*args, **kwargs):
        calls.append(1)
        if len(calls) <= times:
            raise _lost(state)
        return real(*args, **kwargs)

    monkeypatch.setattr(payments, name, staged)
    return calls


def _create(payer="u-1", key="k-1"):
    return payments.create_payment(
        payer_id=payer, method="sbp", idempotency_key=key,
        items=[{"reference_type": host.REFERENCE_TYPE, "reference_key": "inv-1"}])


def _callback(ref):
    return payments.handle_callback("fake", body=STATE.notification(ref),
                                    headers={SIGNATURE_HEADER: SIGNATURE_OK},
                                    source_ip="192.0.2.10")


# ─── What counts as a lost lock wait ─────────────────────────────────


@pytest.mark.parametrize("state,lost", [("40P01", True), ("55P03", True), ("57014", False),
                                        ("08006", False), (None, False)])
def test_only_a_deadlock_or_a_lock_timeout_counts(state, lost):
    assert payments._lock_conflict(_lost(state)) is lost
    assert payments._lock_conflict(ValueError("40P01")) is False


def test_another_database_error_is_not_retried_or_hidden(setup, monkeypatch):
    p, _ = _create()
    STATE.set_status(p.provider_ref, "succeeded")
    calls = _losing(monkeypatch, "_apply_snapshot_once", 5, state="08006")
    with pytest.raises(OperationalError):
        _callback(p.provider_ref)
    assert len(calls) == 1


# ─── Provider callbacks ──────────────────────────────────────────────


def test_a_callback_that_loses_once_is_applied_on_the_retry(setup, monkeypatch):
    p, _ = _create()
    STATE.set_status(p.provider_ref, "succeeded")
    calls = _losing(monkeypatch, "_apply_snapshot_once", 1)
    assert _callback(p.provider_ref) == (200, "applied")
    assert len(calls) == 2
    p.refresh_from_db()
    assert p.status == "succeeded"


@pytest.mark.parametrize("state", ["40P01", "55P03"])
def test_a_callback_that_loses_twice_answers_503_and_writes_nothing(setup, monkeypatch, state):
    p, _ = _create()
    STATE.set_status(p.provider_ref, "succeeded")
    calls = _losing(monkeypatch, "_apply_snapshot_once", 2, state=state)
    assert _callback(p.provider_ref) == (503, "error")
    assert len(calls) == 2
    p.refresh_from_db()
    assert p.status == "pending" and not p.needs_review
    row = PaymentProviderEvent.objects.filter(payment=p).order_by("-received_at").first()
    assert (row.outcome, row.source) == ("error", "callback")
    monkeypatch.undo()
    assert _callback(p.provider_ref) == (200, "applied")         # the redelivery books it
    p.refresh_from_db()
    assert p.status == "succeeded"


def _refunded_once(p):
    STATE.set_status(p.provider_ref, "succeeded")
    _callback(p.provider_ref)
    STATE.refund_status = "pending"
    refund = payments.refund_payment(p.id, idempotency_key="r-1", amount_minor=1000)
    assert refund.status == "pending"
    return refund


def test_a_refund_callback_that_loses_twice_answers_503(setup, monkeypatch):
    p, _ = _create()
    refund = _refunded_once(p)
    STATE.set_refund(refund.provider_ref, "succeeded")
    calls = _losing(monkeypatch, "_apply_refund_once", 2)
    body = STATE.refund_notification(refund.provider_ref)
    answer = payments.handle_callback("fake", body=body, headers={SIGNATURE_HEADER: SIGNATURE_OK},
                                      source_ip="192.0.2.10")
    assert answer == (503, "error") and len(calls) == 2
    refund.refresh_from_db()
    assert refund.status == "pending"


# ─── The poll ────────────────────────────────────────────────────────


def test_the_poll_counts_a_busy_payment_unavailable_and_asks_again(setup, monkeypatch):
    p, _ = _create()
    STATE.set_status(p.provider_ref, "succeeded")
    Payment.objects.filter(pk=p.pk).update(next_check_at=p.created_at)
    _losing(monkeypatch, "_apply_snapshot_once", 10)
    report = payments.poll_payments()
    assert (report["unavailable"], report["errors"]) == (1, 0), report
    p.refresh_from_db()
    assert p.status == "pending" and p.next_check_at > p.created_at


# ─── Creating a payment ──────────────────────────────────────────────


def test_a_claim_that_loses_once_is_taken_on_the_retry(setup, monkeypatch):
    calls = _losing(monkeypatch, "_insert_claim", 1)
    p, created = _create()
    assert created and len(calls) == 2
    assert models.PaymentReferenceClaim.objects.filter(payment=p).count() == 1


def test_a_claim_that_loses_twice_is_refused_in_progress_not_crashed(setup, monkeypatch):
    calls = _losing(monkeypatch, "_insert_claim", 2)
    with pytest.raises(payments.PaymentError) as exc:
        _create()
    assert len(calls) == 2
    assert (exc.value.status, exc.value.key) == (409, "error.409.reference_not_payable")
    assert exc.value.data == {"reason": "payment_in_progress",
                              "reference_type": host.REFERENCE_TYPE, "reference_key": "inv-1"}
    assert not Payment.objects.exists()


def test_a_create_whose_answer_cannot_be_tied_now_stays_an_intent(setup, monkeypatch):
    """The provider answered, but applying the answer lost its lock wait
    twice: the intent is returned as it stands (nothing to open yet) with
    its lease let go, and the next resume ties the same object."""
    _losing(monkeypatch, "_apply_snapshot_once", 2)
    p, created = _create()
    assert created and (p.status, p.provider_ref) == ("created", "")
    assert p.next_check_at is not None and "lock" in p.last_error
    monkeypatch.undo()
    again, created = _create()
    assert not created and again.pk == p.pk
    assert again.status == "pending" and again.provider_ref
    assert len(STATE.objects) == 1


def test_a_rejected_resend_of_an_unapplied_create_keeps_the_intent(setup, monkeypatch):
    """The provider made the object but its answer was not applied; the
    re-send is rejected. That rejection says nothing about the object the
    first send made: the intent stays (resubmit_rejected), never failed —
    a failed payment whose object is then paid would be paid and hidden."""
    _losing(monkeypatch, "_apply_snapshot_once", 2)
    p, _ = _create()
    monkeypatch.undo()
    STATE.fail_next = ["reject"]
    again, _ = _create()
    again = Payment.objects.get(pk=p.pk)
    assert (again.status, again.provider_ref, again.review_reason) == (
        "created", "", "resubmit_rejected")


# ─── Refunds and a person's records ──────────────────────────────────


def test_a_refund_whose_answer_cannot_be_applied_now_stays_pending(setup, monkeypatch):
    p, _ = _create()
    STATE.set_status(p.provider_ref, "succeeded")
    _callback(p.provider_ref)
    _losing(monkeypatch, "_apply_refund_once", 2)
    refund = payments.refund_payment(p.id, idempotency_key="r-1", amount_minor=1000)
    assert refund.status == "pending" and "lock" in refund.last_error
    assert PaymentRefund.objects.count() == 1


def _stuck_intent():
    STATE.fail_next = ["transport"]
    with pytest.raises(payments.PaymentError):
        _create()
    STATE.fail_next = ["reject"]
    p, _ = _create()
    p = Payment.objects.get(pk=p.pk)
    assert (p.status, p.provider_ref, p.review_reason) == ("created", "", "resubmit_rejected")
    return p


def _locked_once_then(monkeypatch, times):
    """The record's own transaction loses its first lock wait(s)."""
    real = payments._transition
    calls = []

    def staged(*args, **kwargs):
        calls.append(1)
        if len(calls) <= times:
            raise _lost()
        return real(*args, **kwargs)

    monkeypatch.setattr(payments, "_transition", staged)
    return calls


def test_a_record_that_loses_once_is_recorded_on_the_retry(setup, monkeypatch):
    p = _stuck_intent()
    calls = _locked_once_then(monkeypatch, 1)
    row = payments.record_payment_outcome(p, actor="ops@desk", note="none there",
                                          outcome="failed")
    assert row.status == "failed" and len(calls) == 2


def test_a_record_that_loses_twice_is_busy_and_writes_nothing(setup, monkeypatch):
    p = _stuck_intent()
    _locked_once_then(monkeypatch, 2)
    with pytest.raises(payments.PaymentBusy):
        payments.record_payment_outcome(p, actor="ops@desk", note="none there",
                                        outcome="failed")
    p.refresh_from_db()
    assert p.status == "created" and p.review_reason == "resubmit_rejected"
    assert models.PaymentReferenceClaim.objects.filter(payment=p).exists()


def test_inside_a_callers_transaction_the_loss_goes_to_the_outermost(setup, monkeypatch):
    calls = _losing(monkeypatch, "_insert_claim", 5)
    p = Payment.objects.none()
    with pytest.raises(OperationalError), transaction.atomic():
        payments._with_lock_retry("test", lambda: payments._insert_claim(p, "t", "k"))
    assert len(calls) == 1


# ─── The backfill ────────────────────────────────────────────────────


def test_the_backfill_reports_a_busy_payment_and_a_rerun_claims_it(setup, monkeypatch):
    p, _ = _create()
    models.PaymentReferenceClaim.objects.all().delete()
    _losing(monkeypatch, "_insert_claim", 1, state="55P03")
    out = io.StringIO()
    call_command("billing_backfill_reference_claims", stdout=out)
    assert f"busy: payment {p.pk}" in out.getvalue()
    assert "claimed 0, contested 0, busy 1" in out.getvalue()
    assert not models.PaymentReferenceClaim.objects.exists()
    out = io.StringIO()
    call_command("billing_backfill_reference_claims", stdout=out)
    assert "claimed 1, contested 0, busy 0" in out.getvalue()


# ─── The claim lock timeout (Postgres) ───────────────────────────────


def test_the_short_lock_wait_is_set_for_its_savepoint_only(setup):
    if connection.vendor != "postgresql":
        with transaction.atomic(), payments._short_lock_wait() as wait:
            assert wait.previous is None                         # a no-op elsewhere
        return
    setup.STAPEL_BILLING = {**setup.STAPEL_BILLING, "PAYMENT_CLAIM_LOCK_TIMEOUT_MS": 250}
    with transaction.atomic(), connection.cursor() as cur:
        cur.execute("SET LOCAL lock_timeout = '7s'")
        with transaction.atomic(), payments._short_lock_wait():
            cur.execute("SHOW lock_timeout")
            assert cur.fetchone()[0] == "250ms"
        cur.execute("SHOW lock_timeout")
        assert cur.fetchone()[0] == "7s"
