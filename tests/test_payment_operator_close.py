"""A person closes a stuck payment: measured first, closed only on a final
"not paid", with a history row naming who closed it and why."""

import os
import threading
import time

import pytest
from django.db import connection, connections, transaction

from stapel_billing import payments
from stapel_billing.models import Payment, PaymentRefund, PaymentStatusChange
from stapel_billing.tests import payment_host as host
from stapel_billing.tests.fake_provider import STATE


@pytest.fixture
def setup(settings, db):
    host.reset()
    STATE.reset()
    settings.STAPEL_BILLING = host.billing_settings(settings.STAPEL_BILLING)
    settings.STAPEL_POSTURE = {**host.PROTOTYPE, "OPTIONS": {"stage": "production"}}
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    return settings


def _create(key="k-1"):
    p, _ = payments.create_payment(
        payer_id="u-1", items=[{"reference_type": host.REFERENCE_TYPE, "reference_key": "inv-1"}],
        method="sbp", idempotency_key=key)
    return p


def _close(p, **kw):
    return payments.close_stuck_payment(p, actor=kw.pop("actor", "ops@desk"),
                                        note=kw.pop("note", "customer gave up"), **kw)


def _refused(p, why, **kw):
    with pytest.raises(payments.PaymentNotClosable) as exc:
        _close(p, **kw)
    assert exc.value.reason == why
    return exc.value


@pytest.mark.parametrize("final", ["failed", "cancelled", "expired"])
def test_a_final_unpaid_answer_closes_the_row_with_who_and_why(setup, final):
    p = _create()
    STATE.set_status(p.provider_ref, final, reason="declined")
    row = _close(p)
    assert row.status == final and row.next_check_at is None
    closed = PaymentStatusChange.objects.get(payment_id=p.pk, reason=payments.OPERATOR_CLOSED)
    assert (closed.actor, closed.note, closed.source) == ("ops@desk", "customer gave up",
                                                          payments.SOURCE_OPERATOR)
    assert closed.to_status == final
    applied = PaymentStatusChange.objects.get(payment_id=p.pk, applied=True, to_status=final)
    assert applied.source == payments.SOURCE_OPERATOR


def test_a_provider_still_open_closes_nothing(setup):
    p = _create()
    _refused(p, "not_final")
    assert Payment.objects.get(pk=p.pk).status in ("created", "pending")
    assert not PaymentStatusChange.objects.filter(reason=payments.OPERATOR_CLOSED).exists()


def test_a_paid_object_is_applied_never_closed(setup):
    p = _create()
    STATE.set_status(p.provider_ref, "succeeded")
    _refused(p, "paid")
    assert Payment.objects.get(pk=p.pk).status == "succeeded"
    assert not PaymentStatusChange.objects.filter(reason=payments.OPERATOR_CLOSED).exists()


def test_money_held_at_the_provider_is_paid(setup):
    p = _create()
    STATE.set_status(p.provider_ref, "pending", held=True)
    _refused(p, "paid")
    assert Payment.objects.get(pk=p.pk).status not in ("failed", "cancelled", "expired")


def test_an_unreachable_provider_closes_nothing(setup):
    p = _create()
    STATE.set_status(p.provider_ref, "failed")
    STATE.fail_next = ["transport"]
    _refused(p, "unmeasured")
    assert Payment.objects.get(pk=p.pk).status in ("created", "pending")


def test_a_raising_resolver_closes_nothing(setup):
    p = _create()
    STATE.set_status(p.provider_ref, "failed")

    def boom(scope_key):
        raise RuntimeError("down")
    setup.STAPEL_BILLING = {**setup.STAPEL_BILLING, "MERCHANT_RESOLVER": boom}
    _refused(p, "unmeasured")
    assert Payment.objects.get(pk=p.pk).status in ("created", "pending")


def test_a_row_without_a_provider_object_cannot_be_measured(setup):
    STATE.fail_next = ["transport"]
    with pytest.raises(payments.PaymentError):
        _create()
    p = Payment.objects.get()
    assert not p.provider_ref
    _refused(p, "no_provider_object")
    assert Payment.objects.get(pk=p.pk).status == "created"


def test_a_final_row_is_not_open(setup):
    p = _create()
    STATE.set_status(p.provider_ref, "failed")
    _close(p)
    fetches = len(STATE.ops("fetch"))
    assert fetches >= 1
    _refused(p, "not_open")
    assert len(STATE.ops("fetch")) == fetches                      # nothing asked
    assert PaymentStatusChange.objects.filter(reason=payments.OPERATOR_CLOSED).count() == 1


def test_an_actor_is_required(setup):
    p = _create()
    STATE.set_status(p.provider_ref, "failed")
    with pytest.raises(ValueError):
        payments.close_stuck_payment(p, actor="  ")
    assert Payment.objects.get(pk=p.pk).status in ("created", "pending")


def test_closing_a_row_given_up_on_clears_its_review(setup):
    p = _create()
    Payment.objects.filter(pk=p.pk).update(next_check_at=None, poll_gave_up_at=p.created_at,
                                           needs_review=True, review_reason="poll_gave_up")
    STATE.set_status(p.provider_ref, "expired")
    row = _close(p)
    assert (row.status, row.needs_review, row.poll_gave_up_at) == ("expired", False, None)


def test_the_public_names_are_exported():
    for name in ("close_stuck_payment", "PaymentNotClosable", "OPERATOR_CLOSED",
                 "RESUBMIT_WINDOW", "close_stuck_refund", "RefundNotClosable",
                 "REFUND_OPERATOR_CLOSED"):
        assert name in payments.__all__


# ─── A stuck refund ──────────────────────────────────────────────────


def _pending_refund():
    p = _create()
    STATE.set_status(p.provider_ref, "succeeded")
    payments.refresh_payment(p)
    STATE.refund_status = "pending"
    refund = payments.refund_payment(p.pk, idempotency_key="r-1", amount_minor=1000)
    assert refund.status == "pending" and refund.provider_ref
    return Payment.objects.get(pk=p.pk), refund


def _close_refund(refund, **kw):
    return payments.close_stuck_refund(refund, actor=kw.pop("actor", "ops@desk"),
                                       note=kw.pop("note", "never paid out"), **kw)


def _refund_refused(refund, why):
    with pytest.raises(payments.RefundNotClosable) as exc:
        _close_refund(refund)
    assert exc.value.reason == why
    assert isinstance(exc.value, payments.PaymentNotClosable)
    return exc.value


@pytest.mark.parametrize("final", ["failed", "canceled"])
def test_a_final_not_refunded_answer_closes_the_refund_with_who_and_why(setup, final):
    p, refund = _pending_refund()
    STATE.set_refund(refund.provider_ref, final, reason="declined")
    row = _close_refund(refund)
    assert row.status == "failed"
    closed = PaymentStatusChange.objects.get(payment_id=p.pk,
                                             reason=payments.REFUND_OPERATOR_CLOSED)
    assert (closed.actor, closed.note, closed.source) == ("ops@desk", "never paid out",
                                                          payments.SOURCE_OPERATOR)
    assert closed.provider_status == final
    again = payments.refund_payment(p.pk, idempotency_key="r-2")     # the amount is free
    assert again.amount_minor == p.amount_minor


def test_a_refund_still_open_at_the_provider_closes_nothing(setup):
    _, refund = _pending_refund()
    _refund_refused(refund, "not_final")
    assert PaymentRefund.objects.get().status == "pending"
    assert not PaymentStatusChange.objects.filter(reason=payments.REFUND_OPERATOR_CLOSED).exists()


def test_a_paid_out_refund_is_applied_never_closed(setup):
    p, refund = _pending_refund()
    STATE.set_refund(refund.provider_ref, "succeeded")
    _refund_refused(refund, "refunded")
    assert PaymentRefund.objects.get().status == "succeeded"
    assert Payment.objects.get(pk=p.pk).refunded_minor == 1000


def test_an_unreachable_provider_closes_no_refund(setup):
    _, refund = _pending_refund()
    STATE.set_refund(refund.provider_ref, "failed")
    STATE.fail_next = ["transport"]
    _refund_refused(refund, "unmeasured")
    assert PaymentRefund.objects.get().status == "pending"


def test_a_raising_resolver_closes_no_refund(setup):
    _, refund = _pending_refund()
    STATE.set_refund(refund.provider_ref, "failed")

    def boom(scope_key):
        raise RuntimeError("down")
    setup.STAPEL_BILLING = {**setup.STAPEL_BILLING, "MERCHANT_RESOLVER": boom}
    _refund_refused(refund, "unmeasured")
    assert PaymentRefund.objects.get().status == "pending"


def test_another_desk_closes_no_refund_and_asks_nobody(setup):
    merchants = dict(setup.STAPEL_BILLING["MERCHANTS"])
    merchants[host.SCOPE_B] = {**merchants[host.SCOPE_B], "desk_ref": "desk-1"}
    setup.STAPEL_BILLING = {**setup.STAPEL_BILLING, "MERCHANTS": dict(merchants)}
    _, refund = _pending_refund()
    STATE.set_refund(refund.provider_ref, "failed")
    merchants[host.SCOPE_B] = {**merchants[host.SCOPE_B], "desk_ref": "desk-2"}
    setup.STAPEL_BILLING = {**setup.STAPEL_BILLING, "MERCHANTS": dict(merchants)}
    asked = len(STATE.ops("fetch_refund"))
    _refund_refused(refund, "unmeasured")
    assert len(STATE.ops("fetch_refund")) == asked
    assert PaymentRefund.objects.get().status == "pending"


def test_a_refund_without_a_provider_object_cannot_be_measured(setup):
    p = _create()
    STATE.set_status(p.provider_ref, "succeeded")
    payments.refresh_payment(p)
    STATE.fail_next = ["transport"]
    with pytest.raises(payments.PaymentError):
        payments.refund_payment(p.pk, idempotency_key="r-1", amount_minor=1000)
    _refund_refused(PaymentRefund.objects.get(), "no_provider_object")


def test_a_final_refund_is_not_open(setup):
    _, refund = _pending_refund()
    STATE.set_refund(refund.provider_ref, "failed")
    _close_refund(refund)
    asked = len(STATE.ops("fetch_refund"))
    _refund_refused(refund, "not_open")
    assert len(STATE.ops("fetch_refund")) == asked
    assert PaymentStatusChange.objects.filter(
        reason=payments.REFUND_OPERATOR_CLOSED).count() == 1


def test_closing_a_refund_needs_an_actor(setup):
    _, refund = _pending_refund()
    STATE.set_refund(refund.provider_ref, "failed")
    with pytest.raises(ValueError):
        payments.close_stuck_refund(refund, actor="")
    assert PaymentRefund.objects.get().status == "pending"


def test_closing_a_refund_given_up_on_clears_its_payments_review(setup):
    p, refund = _pending_refund()
    PaymentRefund.objects.filter(pk=refund.pk).update(next_check_at=None,
                                                      poll_gave_up_at=refund.created_at)
    Payment.objects.filter(pk=p.pk).update(needs_review=True, review_reason="poll_gave_up")
    STATE.set_refund(refund.provider_ref, "failed")
    _close_refund(refund)
    row = Payment.objects.get(pk=p.pk)
    assert (row.needs_review, row.review_reason) == (False, "")


# ─── A refund nobody can measure: a person records its outcome ───────


_NAMES = ("payment.refunded", "payment.refund_failed", "payment.needs_review",
          "payment.review_cleared")
_SEEN: list = []
_SUBSCRIBED = False


@pytest.fixture
def events():
    global _SUBSCRIBED
    if not _SUBSCRIBED:
        from stapel_core.comm import subscribe_action

        for name in _NAMES:
            subscribe_action(name, lambda e, n=name: _SEEN.append((n, e.payload)))
        _SUBSCRIBED = True
    _SEEN.clear()
    return _SEEN


def _facts(seen, name):
    return [p for n, p in seen if n == name and p.get("payment_id")]


def _paid():
    p = _create()
    STATE.set_status(p.provider_ref, "succeeded")
    payments.refresh_payment(p)
    return Payment.objects.get(pk=p.pk)


def _rejected_resend(p, key="r-1", amount_minor=1000):
    """The first send never answered, the re-send was rejected: no provider
    object, billing stopped measuring it, the payment in review."""
    STATE.fail_next = ["transport"]
    with pytest.raises(payments.PaymentError):
        payments.refund_payment(p.pk, idempotency_key=key, amount_minor=amount_minor)
    refund = PaymentRefund.objects.get(payment_id=p.pk, idempotency_key=key)
    STATE.fail_next = ["reject"]
    assert payments.refresh_refund(refund) == payments.REVIEW_RESUBMIT_REJECTED
    refund.refresh_from_db()
    assert (refund.status, refund.provider_ref) == ("pending", "")
    assert refund.poll_gave_up_at is not None
    return refund


def _record(refund, **kw):
    return payments.record_refund_outcome(refund, actor=kw.pop("actor", "ops@desk"),
                                          note=kw.pop("note", "not in the provider's list"),
                                          outcome=kw.pop("outcome", "failed"), **kw)


def _not_recorded(refund, why, **kw):
    with pytest.raises(payments.RefundNotClosable) as exc:
        _record(refund, **kw)
    assert exc.value.reason == why
    return exc.value


def _lost_lock_wait():
    from django.db import OperationalError

    exc = OperationalError("deadlock detected")
    exc.__cause__ = type("PgError", (Exception,), {"sqlstate": "40P01"})("deadlock detected")
    return exc


@pytest.mark.parametrize("losses,recorded", [(1, True), (2, False)])
def test_a_refund_record_that_loses_a_lock_wait_is_run_again_whole(setup, monkeypatch,
                                                                    losses, recorded):
    """The refund's answer is applied inside the record's own transaction:
    a lost lock wait there rolls the whole record back and runs it once
    more; a second loss is PaymentBusy and nothing is written."""
    p = _paid()
    refund = _rejected_resend(p)
    real, calls = payments._apply_refund_once, []

    def staged(*args, **kwargs):
        calls.append(1)
        if len(calls) <= losses:
            raise _lost_lock_wait()
        return real(*args, **kwargs)

    monkeypatch.setattr(payments, "_apply_refund_once", staged)
    if recorded:
        assert _record(refund).status == "failed"
    else:
        with pytest.raises(payments.PaymentBusy):
            _record(refund)
        refund.refresh_from_db()
        assert refund.status == "pending"
        assert not PaymentStatusChange.objects.filter(
            reason=payments.REFUND_OPERATOR_RECORDED).exists()
    assert len(calls) == 2


def test_a_rejected_resend_without_a_provider_object_has_no_close_path(setup):
    p = _paid()
    refund = _rejected_resend(p)
    _refund_refused(refund, "no_provider_object")
    with pytest.raises(payments.PaymentError) as exc:            # the amount is held
        payments.refund_payment(p.pk, idempotency_key="r-2", amount_minor=p.amount_minor)
    assert exc.value.data["refundable_minor"] == p.amount_minor - 1000


def test_a_refund_recorded_failed_frees_its_amount_with_who_and_why(setup, events):
    p = _paid()
    refund = _rejected_resend(p)
    assert Payment.objects.get(pk=p.pk).review_reason == "resubmit_rejected"
    asked = len(STATE.calls)
    row = _record(refund, outcome="failed")
    assert len(STATE.calls) == asked                              # nobody asked
    assert row.status == "failed" and row.pk == refund.pk
    recorded = PaymentStatusChange.objects.get(payment_id=p.pk,
                                               reason=payments.REFUND_OPERATOR_RECORDED)
    assert (recorded.actor, recorded.note, recorded.source, recorded.provider_status) == (
        "ops@desk", "not in the provider's list", payments.SOURCE_OPERATOR, "failed")
    assert (recorded.from_status, recorded.to_status, recorded.applied) == (
        "succeeded", "succeeded", False)
    failed = _facts(events, "payment.refund_failed")
    assert [(f["refund_id"], f["refund_amount_minor"], f["refund_reason"]) for f in failed] == [
        (str(refund.pk), 1000, "operator_recorded")]
    assert not _facts(events, "payment.refunded")
    payment = Payment.objects.get(pk=p.pk)
    assert (payment.needs_review, payment.review_reason, payment.refunded_minor) == (
        False, "", 0)
    cleared = _facts(events, "payment.review_cleared")
    assert [(f["cleared_reason"], f["cleared_by"], f["actor"], f["note"]) for f in cleared] == [
        ("resubmit_rejected", "operator", "ops@desk", "not in the provider's list")]
    again = payments.refund_payment(p.pk, idempotency_key="r-2")  # the amount is free
    assert again.status == "succeeded" and again.amount_minor == p.amount_minor


def test_a_paid_out_refund_is_never_recorded_without_its_provider_object(setup, events):
    """Money that went back has a provider object: it is measured, never
    taken on a person's word."""
    p = _paid()
    refund = _rejected_resend(p)
    with pytest.raises(ValueError, match="close_stuck_refund"):
        _record(refund, outcome="succeeded")
    assert PaymentRefund.objects.get().status == "pending"
    payment = Payment.objects.get(pk=p.pk)
    assert (payment.refunded_minor, payment.review_reason) == (0, "resubmit_rejected")
    assert not _facts(events, "payment.refunded")
    assert not PaymentStatusChange.objects.filter(
        reason=payments.REFUND_OPERATOR_RECORDED).exists()
    assert payments.REFUND_RECORDED_OUTCOMES == ("failed",)


def test_a_refund_with_a_provider_object_is_measured_not_recorded(setup):
    _, refund = _pending_refund()
    PaymentRefund.objects.filter(pk=refund.pk).update(poll_gave_up_at=refund.created_at)
    exc = _not_recorded(refund, "has_provider_object")
    assert "close_stuck_refund" in str(exc)
    assert PaymentRefund.objects.get().status == "pending"
    assert not PaymentStatusChange.objects.filter(
        reason=payments.REFUND_OPERATOR_RECORDED).exists()


def test_a_refund_billing_still_measures_is_not_recorded(setup):
    p = _paid()
    STATE.fail_next = ["transport"]
    with pytest.raises(payments.PaymentError):
        payments.refund_payment(p.pk, idempotency_key="r-1", amount_minor=1000)
    refund = PaymentRefund.objects.get()
    assert refund.poll_gave_up_at is None
    _not_recorded(refund, "not_stopped")
    assert PaymentRefund.objects.get().status == "pending"


def test_a_final_refund_is_not_recorded_again(setup):
    p = _paid()
    refund = _rejected_resend(p)
    _record(refund)
    _not_recorded(refund, "not_open")
    assert PaymentRefund.objects.get().status == "failed"
    assert Payment.objects.get(pk=p.pk).refunded_minor == 0
    assert PaymentStatusChange.objects.filter(
        reason=payments.REFUND_OPERATOR_RECORDED).count() == 1


def test_a_refund_an_older_release_stopped_is_recorded(setup):
    p = _paid()
    STATE.fail_next = ["transport"]
    with pytest.raises(payments.PaymentError):
        payments.refund_payment(p.pk, idempotency_key="r-1", amount_minor=1000)
    PaymentRefund.objects.update(last_error=payments.REFUND_POLL_STOPPED)
    assert _record(PaymentRefund.objects.get()).status == "failed"


def test_a_recorded_refund_owes_its_desk_review_no_more(setup, events):
    p = _paid()
    refund = _rejected_resend(p)
    PaymentRefund.objects.filter(pk=refund.pk).update(desk_changed_at=refund.created_at)
    Payment.objects.filter(pk=p.pk).update(review_reason="desk_unreachable")
    _record(refund, actor="ops@desk", note="checked")
    payment = Payment.objects.get(pk=p.pk)
    assert (payment.needs_review, payment.review_reason) == (False, "")
    assert PaymentRefund.objects.get().desk_changed_at is None
    cleared = _facts(events, "payment.review_cleared")
    assert [(f["cleared_reason"], f["cleared_by"], f["actor"]) for f in cleared] == [
        ("desk_unreachable", "operator", "ops@desk"),
        ("resubmit_rejected", "operator", "ops@desk")]


def test_another_stopped_refund_keeps_the_review(setup, events):
    p = _paid()
    first = _rejected_resend(p, key="r-1")
    _rejected_resend(p, key="r-2")
    _record(first)
    payment = Payment.objects.get(pk=p.pk)
    assert (payment.needs_review, payment.review_reason) == (True, "resubmit_rejected")
    assert not _facts(events, "payment.review_cleared")


@pytest.mark.parametrize("kw", [
    {"actor": " "},
    {"outcome": "refunded"},
    {"outcome": ""},
    {"outcome": "succeeded"},
    {"outcome": "canceled"},
])
def test_a_record_needs_an_actor_and_a_known_outcome(setup, kw):
    p = _paid()
    refund = _rejected_resend(p)
    with pytest.raises(ValueError):
        _record(refund, **kw)
    row = PaymentRefund.objects.get()
    assert row.status == "pending"
    assert Payment.objects.get(pk=p.pk).review_reason == "resubmit_rejected"


@pytest.mark.skipif(not os.environ.get("STAPEL_TEST_DATABASE_URL"),
                    reason="needs a real Postgres: set STAPEL_TEST_DATABASE_URL")
@pytest.mark.django_db(transaction=True)
def test_a_record_waits_for_an_answer_being_applied(settings, caplog):
    """An answer for the refund is being applied right now: it holds the
    payment lock and takes the refund lock while the record already waits.
    The record takes the locks in that order too (no deadlock, not even one
    the retry would absorb), then finds the refund final: it records
    nothing."""
    assert connection.vendor == "postgresql"
    host.reset()
    STATE.reset()
    settings.STAPEL_BILLING = host.billing_settings(settings.STAPEL_BILLING)
    settings.STAPEL_POSTURE = {**host.PROTOTYPE, "OPTIONS": {"stage": "production"}}
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    p = _paid()
    refund = _rejected_resend(p)
    locked = threading.Event()
    outcome = {}

    def answer():
        try:
            with transaction.atomic():
                Payment.objects.select_for_update().get(pk=p.pk)
                locked.set()
                time.sleep(0.8)                      # the record is waiting by now
                PaymentRefund.objects.select_for_update().get(pk=refund.pk)
                PaymentRefund.objects.filter(pk=refund.pk).update(status="succeeded")
            outcome["answer"] = "committed"
        except Exception as exc:  # noqa: BLE001 — a deadlock is the failure reported
            outcome["answer"] = type(exc).__name__
        finally:
            connections.close_all()

    def person():
        try:
            assert locked.wait(timeout=10)
            _record(refund, outcome="failed")
            outcome["recorded"] = True
        except payments.RefundNotClosable as exc:
            outcome["refused"] = exc.reason
        except Exception as exc:  # noqa: BLE001
            outcome["recorded"] = type(exc).__name__
        finally:
            connections.close_all()

    threads = [threading.Thread(target=answer), threading.Thread(target=person)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
    assert not any(t.is_alive() for t in threads)
    assert outcome == {"answer": "committed", "refused": "not_open"}
    assert not any("lost a lock wait" in r.getMessage() for r in caplog.records)
    assert PaymentRefund.objects.get().status == "succeeded"
    assert not PaymentStatusChange.objects.filter(
        reason=payments.REFUND_OPERATOR_RECORDED).exists()


# ─── An intent nobody can measure: a person records it unpaid ────────


_PAY_NAMES = ("payment.failed",)
_PAY_SEEN: list = []
_PAY_SUBSCRIBED = False


@pytest.fixture
def pay_events(events):
    global _PAY_SUBSCRIBED
    if not _PAY_SUBSCRIBED:
        from stapel_core.comm import subscribe_action

        for name in _PAY_NAMES:
            subscribe_action(name, lambda e, n=name: _PAY_SEEN.append((n, e.payload)))
        _PAY_SUBSCRIBED = True
    _PAY_SEEN.clear()
    return events, _PAY_SEEN


def _stuck_intent(key="k-1", payer="u-1"):
    """The first submit never answered, its re-submit was rejected: an intent
    without a provider object that is neither re-sent nor expired."""
    STATE.fail_next = ["transport"]
    with pytest.raises(payments.PaymentError):
        payments.create_payment(
            payer_id=payer, method="sbp", idempotency_key=key,
            items=[{"reference_type": host.REFERENCE_TYPE, "reference_key": "inv-1"}])
    STATE.fail_next = ["reject"]
    p, _ = payments.create_payment(
        payer_id=payer, method="sbp", idempotency_key=key,
        items=[{"reference_type": host.REFERENCE_TYPE, "reference_key": "inv-1"}])
    p = Payment.objects.get(pk=p.pk)
    assert (p.status, p.provider_ref, p.review_reason) == ("created", "", "resubmit_rejected")
    assert p.poll_gave_up_at is not None and p.next_check_at is None
    return p


def _second_payer():
    return payments.create_payment(
        payer_id="u-2", method="sbp", idempotency_key="k-2",
        items=[{"reference_type": host.REFERENCE_TYPE, "reference_key": "inv-1"}])


def _record_payment(p, **kw):
    return payments.record_payment_outcome(p, actor=kw.pop("actor", "ops@desk"),
                                           note=kw.pop("note", "no such payment at the provider"),
                                           outcome=kw.pop("outcome", "failed"), **kw)


def _payment_not_recorded(p, why, **kw):
    with pytest.raises(payments.PaymentNotClosable) as exc:
        _record_payment(p, **kw)
    assert exc.value.reason == why
    return exc.value


def test_a_stuck_intent_holds_its_reference_and_has_no_close_path(setup):
    p = _stuck_intent()
    _refused(p, "no_provider_object")
    with pytest.raises(payments.PaymentError) as exc:
        _second_payer()
    assert (exc.value.status, exc.value.data["reason"]) == (409, "payment_in_progress")


@pytest.mark.parametrize("outcome", ["failed", "cancelled"])
def test_an_intent_recorded_unpaid_frees_its_reference(setup, pay_events, outcome):
    events, failed = pay_events
    p = _stuck_intent()
    asked = len(STATE.calls)
    row = _record_payment(p, outcome=outcome)
    assert len(STATE.calls) == asked                              # nobody asked
    assert (row.status, row.status_reason, row.needs_review, row.review_reason) == (
        outcome, "recorded_by_operator", False, "")
    assert row.poll_gave_up_at is None and row.finished_at is not None
    recorded = PaymentStatusChange.objects.get(payment_id=p.pk,
                                               reason=payments.OPERATOR_RECORDED)
    assert (recorded.actor, recorded.note, recorded.source, recorded.provider_status) == (
        "ops@desk", "no such payment at the provider", payments.SOURCE_OPERATOR, outcome)
    assert (recorded.from_status, recorded.to_status, recorded.applied) == (
        outcome, outcome, False)
    applied = PaymentStatusChange.objects.get(payment_id=p.pk, applied=True, to_status=outcome)
    assert applied.source == payments.SOURCE_OPERATOR
    assert [(f["payment_id"], f["status"]) for _, f in failed] == [(str(p.pk), outcome)]
    cleared = _facts(events, "payment.review_cleared")
    assert [(f["cleared_reason"], f["cleared_by"], f["actor"], f["note"]) for f in cleared] == [
        ("resubmit_rejected", "operator", "ops@desk", "no such payment at the provider")]
    second, created = _second_payer()                            # the reference is free
    assert created and second.pk != p.pk


def test_a_paid_intent_is_never_recorded_without_its_provider_object(setup):
    p = _stuck_intent()
    with pytest.raises(ValueError, match="close_stuck_payment"):
        _record_payment(p, outcome="succeeded")
    row = Payment.objects.get(pk=p.pk)
    assert (row.status, row.review_reason) == ("created", "resubmit_rejected")
    assert not PaymentStatusChange.objects.filter(reason=payments.OPERATOR_RECORDED).exists()
    assert payments.PAYMENT_RECORDED_OUTCOMES == ("failed", "cancelled")


def test_a_payment_with_a_provider_object_is_measured_not_recorded(setup):
    p = _create()
    Payment.objects.filter(pk=p.pk).update(poll_gave_up_at=p.created_at)
    exc = _payment_not_recorded(p, "has_provider_object")
    assert "close_stuck_payment" in str(exc)
    assert Payment.objects.get(pk=p.pk).status in ("created", "pending")
    with pytest.raises(payments.PaymentError):                   # the claim is kept
        _second_payer()


def test_an_intent_billing_still_submits_is_not_recorded(setup):
    STATE.fail_next = ["transport"]
    with pytest.raises(payments.PaymentError):
        _create()
    p = Payment.objects.get()
    assert p.poll_gave_up_at is None
    _payment_not_recorded(p, "not_stopped")
    assert Payment.objects.get(pk=p.pk).status == "created"
    with pytest.raises(payments.PaymentError):                   # the claim is kept
        _second_payer()


def test_a_final_payment_is_not_recorded(setup):
    p = _stuck_intent()
    _record_payment(p)
    _payment_not_recorded(p, "not_open", outcome="cancelled")
    assert Payment.objects.get(pk=p.pk).status == "failed"
    assert PaymentStatusChange.objects.filter(reason=payments.OPERATOR_RECORDED).count() == 1


def test_a_record_releases_only_its_own_claim(setup):
    from stapel_billing.models import PaymentReferenceClaim

    host.add_invoice("inv-2", scope=host.SCOPE_B)
    p = _stuck_intent()
    other, _ = payments.create_payment(
        payer_id="u-3", method="sbp", idempotency_key="k-3",
        items=[{"reference_type": host.REFERENCE_TYPE, "reference_key": "inv-2"}])
    _record_payment(p)
    assert list(PaymentReferenceClaim.objects.values_list("payment_id", flat=True)) == [other.pk]


@pytest.mark.parametrize("kw", [
    {"actor": " "},
    {"outcome": ""},
    {"outcome": "expired"},
    {"outcome": "succeeded"},
])
def test_a_payment_record_needs_an_actor_and_an_unpaid_outcome(setup, kw):
    p = _stuck_intent()
    with pytest.raises(ValueError):
        _record_payment(p, **kw)
    row = Payment.objects.get(pk=p.pk)
    assert (row.status, row.review_reason) == ("created", "resubmit_rejected")
    with pytest.raises(payments.PaymentError):
        _second_payer()


@pytest.mark.skipif(not os.environ.get("STAPEL_TEST_DATABASE_URL"),
                    reason="needs a real Postgres: set STAPEL_TEST_DATABASE_URL")
@pytest.mark.django_db(transaction=True)
def test_the_next_payer_waits_for_a_record_in_progress(settings, monkeypatch):
    """A person records the stuck intent unpaid while the next payer meets
    its claim. The record holds the payment row from before it releases the
    claim (payment, then claim): the next payer waits on that lock, then
    finds the holder ended and the reference free."""
    assert connection.vendor == "postgresql"
    host.reset()
    STATE.reset()
    settings.STAPEL_BILLING = host.billing_settings(settings.STAPEL_BILLING)
    settings.STAPEL_POSTURE = {**host.PROTOTYPE, "OPTIONS": {"stage": "production"}}
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    p = _stuck_intent()
    releasing = threading.Event()
    real = payments._release_claims
    outcome = {}

    def staged(payment):
        if str(payment.pk) == str(p.pk):
            releasing.set()
            time.sleep(0.8)                          # the next payer is waiting by now
        return real(payment)

    monkeypatch.setattr(payments, "_release_claims", staged)

    def person():
        try:
            outcome["record"] = _record_payment(p).status
        except Exception as exc:  # noqa: BLE001
            outcome["record"] = repr(exc)
        finally:
            connections.close_all()

    def next_payer():
        try:
            assert releasing.wait(timeout=10)
            payment, created = _second_payer()
            outcome["next"] = ("created", created)
        except payments.PaymentError as exc:
            outcome["next"] = (exc.status, (exc.data or {}).get("reason"))
        except Exception as exc:  # noqa: BLE001
            outcome["next"] = repr(exc)
        finally:
            connections.close_all()

    threads = [threading.Thread(target=person), threading.Thread(target=next_payer)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
    assert not any(t.is_alive() for t in threads)
    assert outcome == {"record": "failed", "next": ("created", True)}


# ─── An intent whose object exists at the provider: a person attaches it ──


def _lost_then_rejected(key="k-1", payer="u-1"):
    """The first submit created an object and its answer was lost; the
    re-submit was rejected. The row has no provider object, the provider
    holds one naming the payment."""
    STATE.fail_next = ["lost"]
    with pytest.raises(payments.PaymentError):
        payments.create_payment(
            payer_id=payer, method="sbp", idempotency_key=key,
            items=[{"reference_type": host.REFERENCE_TYPE, "reference_key": "inv-1"}])
    STATE.fail_next = ["reject"]
    p, _ = payments.create_payment(
        payer_id=payer, method="sbp", idempotency_key=key,
        items=[{"reference_type": host.REFERENCE_TYPE, "reference_key": "inv-1"}])
    p = Payment.objects.get(pk=p.pk)
    assert (p.status, p.provider_ref, p.review_reason) == ("created", "", "resubmit_rejected")
    [ref] = [r for r, o in STATE.objects.items() if o["payment_id"] == str(p.pk)]
    return p, ref


def _attach(p, ref, **kw):
    return payments.attach_provider_object(p, provider_ref=ref,
                                           actor=kw.pop("actor", "ops@desk"),
                                           note=kw.pop("note", "found it in the shop's list"),
                                           **kw)


def _not_attached(p, ref, why, **kw):
    with pytest.raises(payments.PaymentNotClosable) as exc:
        _attach(p, ref, **kw)
    assert exc.value.reason == why
    row = Payment.objects.get(pk=p.pk)
    assert not PaymentStatusChange.objects.filter(reason=payments.OPERATOR_ATTACHED).exists()
    return row, exc.value


def test_an_intent_with_an_object_at_the_provider_holds_its_reference(setup):
    p, ref = _lost_then_rejected()
    _refused(p, "no_provider_object")
    with pytest.raises(payments.PaymentError) as exc:
        _second_payer()
    assert exc.value.data["reason"] == "payment_in_progress"
    assert Payment.objects.get(pk=p.pk).status == "created"


@pytest.mark.parametrize("final", ["failed", "cancelled", "expired"])
def test_an_attached_unpaid_object_ends_the_payment_and_frees_its_reference(setup, pay_events,
                                                                            final):
    events, failed = pay_events
    p, ref = _lost_then_rejected()
    STATE.set_status(ref, final, reason="declined")
    fetches = len(STATE.ops("fetch"))
    row = _attach(p, ref)
    assert len(STATE.ops("fetch")) == fetches + 1                   # measured first
    assert (row.status, row.provider_ref, row.needs_review, row.review_reason) == (
        final, ref, False, "")
    assert row.poll_gave_up_at is None and row.next_check_at is None
    attached = PaymentStatusChange.objects.get(payment_id=p.pk,
                                               reason=payments.OPERATOR_ATTACHED)
    assert (attached.actor, attached.note, attached.source, attached.provider_status) == (
        "ops@desk", "found it in the shop's list", payments.SOURCE_OPERATOR, final)
    applied = PaymentStatusChange.objects.get(payment_id=p.pk, applied=True, to_status=final)
    assert applied.source == payments.SOURCE_OPERATOR
    journal = p.provider_events.get(event_type="operator_attach")
    assert (journal.provider_ref, journal.source, journal.verified) == (
        ref, payments.SOURCE_OPERATOR, True)
    assert "ops@desk" in journal.reason
    assert [f["status"] for _, f in failed] == [final]
    cleared = _facts(events, "payment.review_cleared")
    assert [(f["cleared_reason"], f["cleared_by"], f["actor"]) for f in cleared] == [
        ("resubmit_rejected", "operator", "ops@desk")]
    second, created = _second_payer()
    assert created and second.pk != p.pk


def test_an_attached_paid_object_completes_the_payment_and_keeps_the_reference(setup):
    p, ref = _lost_then_rejected()
    STATE.set_status(ref, "succeeded")
    row = _attach(p, ref)
    assert (row.status, row.provider_ref, row.needs_review) == ("succeeded", ref, False)
    with pytest.raises(payments.PaymentError) as exc:
        _second_payer()
    assert exc.value.data["reason"] == "paid"


def test_an_attached_open_object_is_polled_and_owes_no_review(setup, events):
    """The object exists now: the rejected re-submit owes nothing more. The
    payment is polled by the usual path; the review clears at the attach."""
    p, ref = _lost_then_rejected()
    row = _attach(p, ref)
    assert (row.status, row.provider_ref) == ("pending", ref)
    assert (row.needs_review, row.review_reason, row.poll_gave_up_at) == (False, "", None)
    assert row.next_check_at is not None
    cleared = _facts(events, "payment.review_cleared")
    assert [(f["cleared_reason"], f["cleared_by"]) for f in cleared] == [
        ("resubmit_rejected", "operator")]
    with pytest.raises(payments.PaymentError):                      # still in progress
        _second_payer()
    STATE.set_status(ref, "failed")
    payments.refresh_payment(Payment.objects.get(pk=p.pk))
    assert Payment.objects.get(pk=p.pk).status == "failed"
    second, created = _second_payer()
    assert created


def test_somebody_elses_object_is_not_attached(setup):
    p, ref = _lost_then_rejected()
    other = STATE.add_object(account_id=STATE.objects[ref]["account_id"],
                             amount_minor=p.amount_minor, status="failed",
                             payment_id="0b7c1c3e-5d2a-4f8e-9a71-2c4d5e6f7a80")
    row, exc = _not_attached(p, other, "foreign_object")
    assert (row.status, row.provider_ref, row.review_reason) == ("created", "", "resubmit_rejected")
    assert "names payment 0b7c1c3e" in str(exc)                     # refused before applying
    refused = p.provider_events.get(event_type="operator_attach")
    assert (refused.provider_ref, refused.verified, refused.outcome) == (other, False, "refused")


def test_an_object_that_names_no_payment_is_not_attached(setup):
    p, ref = _lost_then_rejected()
    STATE.objects[ref]["payment_id"] = ""
    STATE.set_status(ref, "failed")
    row, exc = _not_attached(p, ref, "foreign_object")
    assert (row.status, row.provider_ref) == ("created", "")
    assert "names payment none" in str(exc)


def _answering(monkeypatch, **change):
    """The provider's answer for the object differs from what it stores."""
    from dataclasses import replace

    from stapel_billing.tests.fake_provider import FakeProvider

    real = FakeProvider.fetch_payment

    def fetch(self, *, merchant, provider_ref):
        return replace(real(self, merchant=merchant, provider_ref=provider_ref), **change)
    monkeypatch.setattr(FakeProvider, "fetch_payment", fetch)


@pytest.mark.parametrize("change", [{"account_id": "another-shop"}, {"provider_ref": "another"}])
def test_an_answer_about_another_object_or_account_is_not_attached(setup, monkeypatch, change):
    p, ref = _lost_then_rejected()
    STATE.set_status(ref, "failed")
    _answering(monkeypatch, **change)
    row, _ = _not_attached(p, ref, "foreign_object")
    assert (row.status, row.provider_ref) == ("created", "")


def test_an_object_is_not_attached_through_a_changed_desk(setup):
    p, ref = _lost_then_rejected()
    STATE.set_status(ref, "failed")
    merchants = dict(setup.STAPEL_BILLING["MERCHANTS"])
    merchants[host.SCOPE_B] = {**merchants[host.SCOPE_B], "account_id": "another-shop"}
    setup.STAPEL_BILLING = {**setup.STAPEL_BILLING, "MERCHANTS": merchants}
    asked = len(STATE.ops("fetch"))
    row, _ = _not_attached(p, ref, "unmeasured")
    assert len(STATE.ops("fetch")) == asked                         # nothing asked
    assert row.provider_ref == ""


@pytest.mark.parametrize("meanwhile", ["closed", "tied"])
def test_a_payment_that_changed_while_measured_is_not_attached(setup, monkeypatch, meanwhile):
    """The decision is re-taken under the payment row lock: a payment that
    ended or got its object while the person's object was being fetched
    is left as it is."""
    from stapel_billing.tests.fake_provider import FakeProvider

    p, ref = _lost_then_rejected()
    STATE.set_status(ref, "failed")
    real = FakeProvider.fetch_payment

    def fetch(self, *, merchant, provider_ref):
        if meanwhile == "closed":
            Payment.objects.filter(pk=p.pk).update(status="cancelled")
        else:
            Payment.objects.filter(pk=p.pk).update(provider_ref="tied-by-a-callback")
        return real(self, merchant=merchant, provider_ref=provider_ref)
    monkeypatch.setattr(FakeProvider, "fetch_payment", fetch)
    row, _ = _not_attached(p, ref, "not_open" if meanwhile == "closed" else "has_provider_object")
    assert (row.status, row.provider_ref) == (
        ("cancelled", "") if meanwhile == "closed" else ("created", "tied-by-a-callback"))


@pytest.mark.parametrize("change", [{"amount_minor": 1}, {"amount_minor": None},
                                    {"currency": "USD"}])
def test_an_object_for_another_sum_is_not_attached(setup, change):
    p, ref = _lost_then_rejected()
    STATE.objects[ref].update(change)
    STATE.set_status(ref, "failed")
    row, _ = _not_attached(p, ref, "amount_mismatch")
    assert (row.status, row.provider_ref) == ("created", "")
    with pytest.raises(payments.PaymentError):                      # the claim is kept
        _second_payer()


def test_an_object_that_cannot_be_measured_is_not_attached(setup):
    p, ref = _lost_then_rejected()
    STATE.set_status(ref, "failed")
    STATE.fail_next = ["transport"]
    row, _ = _not_attached(p, ref, "unmeasured")
    assert (row.status, row.provider_ref) == ("created", "")
    _not_attached(p, "no-such-object", "unmeasured")


def test_an_object_is_not_attached_through_another_desk(setup):
    p, ref = _lost_then_rejected()
    STATE.set_status(ref, "failed")

    def boom(scope_key):
        raise RuntimeError("down")
    setup.STAPEL_BILLING = {**setup.STAPEL_BILLING, "MERCHANT_RESOLVER": boom}
    row, _ = _not_attached(p, ref, "unmeasured")
    assert row.provider_ref == ""


def test_a_payment_with_its_object_is_not_attached_again(setup):
    p = _create()
    calls = len(STATE.calls)
    row, exc = _not_attached(p, p.provider_ref, "has_provider_object")
    assert "close_stuck_payment" in str(exc)
    assert len(STATE.calls) == calls                                # nothing asked


def test_a_final_payment_is_not_attached(setup):
    p, ref = _lost_then_rejected()
    _record_payment(p)
    calls = len(STATE.calls)
    _not_attached(p, ref, "not_open")
    assert len(STATE.calls) == calls


@pytest.mark.parametrize("kw", [{"actor": " "}, {"provider_ref": " "}])
def test_an_attach_needs_an_actor_and_an_object(setup, kw):
    p, ref = _lost_then_rejected()
    ref = kw.pop("provider_ref", ref)
    with pytest.raises(ValueError):
        _attach(p, ref, **kw)
    assert Payment.objects.get(pk=p.pk).provider_ref == ""


@pytest.mark.skipif(not os.environ.get("STAPEL_TEST_DATABASE_URL"),
                    reason="needs a real Postgres: set STAPEL_TEST_DATABASE_URL")
@pytest.mark.django_db(transaction=True)
def test_the_next_payer_waits_for_an_attach_in_progress(settings, monkeypatch):
    """A person attaches a failed object while the next payer meets the
    payment's claim. The attach holds the payment row from before it
    releases the claim (payment, then claim): the next payer waits on that
    lock, then finds the reference free."""
    assert connection.vendor == "postgresql"
    host.reset()
    STATE.reset()
    settings.STAPEL_BILLING = host.billing_settings(settings.STAPEL_BILLING)
    settings.STAPEL_POSTURE = {**host.PROTOTYPE, "OPTIONS": {"stage": "production"}}
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    p, ref = _lost_then_rejected()
    STATE.set_status(ref, "failed")
    releasing = threading.Event()
    real = payments._release_claims
    outcome = {}

    def staged(payment):
        if str(payment.pk) == str(p.pk):
            releasing.set()
            time.sleep(0.8)
        return real(payment)

    monkeypatch.setattr(payments, "_release_claims", staged)

    def person():
        try:
            outcome["attach"] = _attach(p, ref).status
        except Exception as exc:  # noqa: BLE001
            outcome["attach"] = repr(exc)
        finally:
            connections.close_all()

    def next_payer():
        try:
            assert releasing.wait(timeout=10)
            _, created = _second_payer()
            outcome["next"] = ("created", created)
        except payments.PaymentError as exc:
            outcome["next"] = (exc.status, (exc.data or {}).get("reason"))
        except Exception as exc:  # noqa: BLE001
            outcome["next"] = repr(exc)
        finally:
            connections.close_all()

    threads = [threading.Thread(target=person), threading.Thread(target=next_payer)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
    assert not any(t.is_alive() for t in threads)
    assert outcome == {"attach": "failed", "next": ("created", True)}


def test_the_record_names_are_exported():
    for name in ("record_payment_outcome", "OPERATOR_RECORDED", "PAYMENT_RECORDED_OUTCOMES",
                 "attach_provider_object", "OPERATOR_ATTACHED",
                 "record_refund_outcome", "REFUND_OPERATOR_RECORDED"):
        assert name in payments.__all__
