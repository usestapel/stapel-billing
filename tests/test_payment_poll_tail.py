"""Polling never stops silently.

At the give-up horizon a payment (or a refund) with a provider object enters
a slow tail instead of leaving the poll set. A final "not paid" answer in the
tail closes it the usual way; a final "paid" applies by the usual rules; no
final answer by the end of the tail — the provider kept answering non-final,
or nobody could ask it — leaves the row as it is and flags ``poll_gave_up``
on the payment. A re-submit of a lost create (payment or refund) that the
provider rejects is flagged ``resubmit_rejected`` and never closes the row.
"""

from datetime import timedelta

import pytest
from django.utils import timezone

from stapel_billing import payments
from stapel_billing.models import Payment, PaymentRefund, PaymentStatusChange
from stapel_billing.providers.base import ProviderUnavailable
from stapel_billing.tests import payment_host as host
from stapel_billing.tests.fake_provider import (
    SIGNATURE_HEADER,
    SIGNATURE_OK,
    STATE,
    FakeProvider,
)

H = 3600
GIVE_UP = 4 * H
TAIL = 24 * H
TAIL_INTERVAL = 2 * H

_NAMES = ("payment.completed", "payment.failed", "payment.needs_review",
          "payment.refunded", "payment.refund_failed", "payment.review_cleared")
_SEEN: list = []
_SUBSCRIBED = False


def _subscribe():
    global _SUBSCRIBED
    if _SUBSCRIBED:
        return
    from stapel_core.comm import subscribe_action

    for name in _NAMES:
        subscribe_action(name, lambda e, n=name: _SEEN.append((n, e.payload)))
    _SUBSCRIBED = True


@pytest.fixture
def events():
    _subscribe()
    _SEEN.clear()
    return _SEEN


def _facts(seen, name=None):
    return [(n, p) for n, p in seen if p.get("payment_id") and (name is None or n == name)]


class Clock:
    def __init__(self):
        self.t = timezone.now()

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += timedelta(seconds=seconds)


@pytest.fixture
def clock(monkeypatch):
    import django.utils.timezone as tz

    c = Clock()
    monkeypatch.setattr(tz, "now", c)
    return c


@pytest.fixture
def setup(settings, db):
    host.reset()
    STATE.reset()
    settings.STAPEL_BILLING = {
        **host.billing_settings(settings.STAPEL_BILLING),
        "PAYMENT_POLL_GIVE_UP_SECONDS": GIVE_UP,
        "PAYMENT_POLL_TAIL_SECONDS": TAIL,
        "PAYMENT_POLL_TAIL_INTERVAL_SECONDS": TAIL_INTERVAL,
    }
    settings.STAPEL_POSTURE = host.PROTOTYPE
    for i in range(6):
        host.add_invoice(f"inv-{i}", scope=host.SCOPE_B)
    return settings


def _conf(settings, **values):
    settings.STAPEL_BILLING = {**settings.STAPEL_BILLING, **values}


def _create(key="k-1", inv="inv-0"):
    return payments.create_payment(
        payer_id="u-1", method="sbp", idempotency_key=key,
        items=[{"reference_type": host.REFERENCE_TYPE, "reference_key": inv}])


def _callback(ref, payment_id=None):
    return payments.handle_callback(
        "fake", body=STATE.notification(ref, payment_id=payment_id),
        headers={SIGNATURE_HEADER: SIGNATURE_OK}, source_ip="192.0.2.10")


def _run(clock, seconds, *, cron=True, step=1800):
    while seconds > 0:
        clock.advance(min(step, seconds))
        seconds -= step
        if cron:
            payments.poll_payments()


def _paid(clock):
    p, _ = _create()
    STATE.set_status(p.provider_ref, "succeeded")
    _callback(p.provider_ref)
    return Payment.objects.get(pk=p.pk)


def _unavailable(self, **kw):
    raise ProviderUnavailable("down")


# ─── Payments: the tail ──────────────────────────────────────────────


def test_a_payment_paid_after_the_horizon_without_a_callback_is_found(setup, clock, events):
    p, _ = _create()
    _run(clock, GIVE_UP + 2 * H)
    row = Payment.objects.get(pk=p.pk)
    assert row.status == "pending" and row.next_check_at is not None
    assert row.poll_tail_at is not None and not row.needs_review
    STATE.set_status(p.provider_ref, "succeeded")
    _run(clock, TAIL_INTERVAL + 1800)
    row = Payment.objects.get(pk=p.pk)
    assert (row.status, row.needs_review, row.next_check_at) == ("succeeded", False, None)
    assert [n for n, _ in _facts(events)] == ["payment.completed"]


def test_a_scheduler_down_past_the_horizon_then_a_transport_failure(setup, clock, events):
    p, _ = _create()
    STATE.set_status(p.provider_ref, "succeeded")         # the callback is lost
    _run(clock, GIVE_UP + 60, cron=False)
    STATE.fail_next = ["transport"]
    payments.poll_payments()
    assert Payment.objects.get(pk=p.pk).status == "pending"
    _run(clock, TAIL_INTERVAL + 1800)
    assert Payment.objects.get(pk=p.pk).status == "succeeded"
    assert [n for n, _ in _facts(events)] == ["payment.completed"]


def test_a_resolver_raising_through_the_horizon_does_not_stop_the_payment(setup, clock):
    p, _ = _create()
    STATE.set_status(p.provider_ref, "succeeded")
    healthy = dict(setup.STAPEL_BILLING)

    def boom(scope_key):
        raise RuntimeError("resolver backend down")

    _conf(setup, MERCHANT_RESOLVER=boom)
    _run(clock, GIVE_UP + 4 * H)
    row = Payment.objects.get(pk=p.pk)
    assert (row.status, row.next_check_at is not None, row.needs_review) == ("pending", True, False)
    setup.STAPEL_BILLING = healthy
    _run(clock, TAIL_INTERVAL + 1800)
    assert Payment.objects.get(pk=p.pk).status == "succeeded"


def test_a_final_unpaid_answer_in_the_tail_closes_the_payment(setup, clock, events):
    p, _ = _create()
    _run(clock, GIVE_UP + 1800)
    STATE.set_status(p.provider_ref, "cancelled", reason="expired_on_confirmation")
    _run(clock, TAIL_INTERVAL + 1800)
    row = Payment.objects.get(pk=p.pk)
    assert (row.status, row.needs_review, row.next_check_at) == ("cancelled", False, None)
    assert [n for n, _ in _facts(events)] == ["payment.failed"]


def test_no_final_answer_by_the_end_of_the_tail_flags_poll_gave_up(setup, clock, events):
    p, _ = _create()
    _run(clock, GIVE_UP + TAIL + 2 * TAIL_INTERVAL)
    row = Payment.objects.get(pk=p.pk)
    assert (row.status, row.needs_review, row.review_reason) == ("pending", True, "poll_gave_up")
    assert row.next_check_at is None and row.poll_gave_up_at is not None
    assert row.last_error == ""                       # evidence never lives in last_error
    review = _facts(events, "payment.needs_review")
    assert [(f["review_reason"], f["resolution"]) for _, f in review] == [("poll_gave_up", "manual")]
    assert not _facts(events, "payment.failed")
    _run(clock, 3 * TAIL_INTERVAL)                    # stays put, one fact
    assert len(_facts(events, "payment.needs_review")) == 1


def test_an_unmeasurable_payment_is_never_closed(setup, clock, events, monkeypatch):
    p, _ = _create()
    monkeypatch.setattr(FakeProvider, "fetch_payment", _unavailable)
    _run(clock, GIVE_UP + TAIL + 2 * TAIL_INTERVAL)
    row = Payment.objects.get(pk=p.pk)
    assert (row.status, row.review_reason, row.next_check_at) == ("pending", "poll_gave_up", None)
    assert not _facts(events, "payment.failed")


def test_a_final_measurement_clears_poll_gave_up(setup, clock, events):
    p, _ = _create()
    _run(clock, GIVE_UP + TAIL + 2 * TAIL_INTERVAL)
    payments.refresh_payment(Payment.objects.get(pk=p.pk))       # still pending: stays flagged
    row = Payment.objects.get(pk=p.pk)
    assert (row.needs_review, row.review_reason) == (True, "poll_gave_up")
    assert not _facts(events, "payment.review_cleared")
    STATE.set_status(p.provider_ref, "succeeded")
    payments.refresh_payment(row)
    row = Payment.objects.get(pk=p.pk)
    assert (row.status, row.needs_review, row.poll_gave_up_at) == ("succeeded", False, None)
    cleared = _facts(events, "payment.review_cleared")
    assert [(f["cleared_reason"], f["cleared_by"]) for _, f in cleared] == [
        ("poll_gave_up", "measurement")]
    assert [n for n, _ in _facts(events)][-2:] == ["payment.review_cleared", "payment.completed"]


def test_resolve_review_ends_poll_gave_up(setup, clock, events):
    p, _ = _create()
    _run(clock, GIVE_UP + TAIL + 2 * TAIL_INTERVAL)
    payments.resolve_review(p, actor="ops-1", note="checked at the provider")
    row = Payment.objects.get(pk=p.pk)
    assert (row.needs_review, row.poll_gave_up_at, row.status) == (False, None, "pending")


def test_the_tail_keeps_flagging_desk_unreachable_at_the_horizon(setup, clock, events):
    merchants = dict(setup.STAPEL_BILLING["MERCHANTS"])
    merchants[host.SCOPE_B] = {**merchants[host.SCOPE_B], "desk_ref": "desk-1"}
    _conf(setup, MERCHANTS=merchants)
    p, _ = _create()
    merchants[host.SCOPE_B] = {**merchants[host.SCOPE_B], "desk_ref": "desk-2"}
    _conf(setup, MERCHANTS=dict(merchants))
    _run(clock, GIVE_UP + 1800)
    row = Payment.objects.get(pk=p.pk)
    assert row.review_reason == "desk_unreachable" and row.next_check_at is not None
    STATE.set_status(p.provider_ref, "succeeded")
    merchants[host.SCOPE_B] = {**merchants[host.SCOPE_B], "desk_ref": "desk-1"}
    _conf(setup, MERCHANTS=merchants)
    _run(clock, TAIL_INTERVAL + 2 * H)
    row = Payment.objects.get(pk=p.pk)
    assert (row.status, row.needs_review) == ("succeeded", False)
    cleared = _facts(events, "payment.review_cleared")
    assert ("desk_unreachable", "measurement") in [
        (f["cleared_reason"], f["cleared_by"]) for _, f in cleared]


def test_tail_rows_are_asked_after_live_rows_within_their_own_budget(setup, clock):
    old = [_create(key=f"k-old-{i}", inv=f"inv-{i}")[0] for i in range(3)]
    _run(clock, GIVE_UP + 1800)
    assert all(Payment.objects.get(pk=o.pk).poll_tail_at for o in old)
    clock.advance(TAIL_INTERVAL)
    young = _create(key="k-young", inv="inv-5")[0]
    Payment.objects.filter(pk=young.pk).update(next_check_at=clock() - timedelta(days=9))
    _conf(setup, PAYMENT_POLL_BATCH=1, PAYMENT_POLL_TAIL_BATCH=2)
    attempts = Payment.objects.get(pk=young.pk).check_attempts
    STATE.calls.clear()
    report = payments.poll_payments()
    fetched = [c for c in STATE.calls if c["op"] == "fetch"]
    assert len(fetched) == 3                          # one live + two of the tail
    assert Payment.objects.get(pk=young.pk).check_attempts == attempts + 1
    assert report["tail_checked"] == 2 and report["truncated"] is True
    due = Payment.objects.filter(pk__in=[o.pk for o in old], next_check_at__lte=clock())
    assert due.count() == 1                           # the third waits for the next run


def test_tail_interval_and_length_follow_the_settings(setup, clock):
    p, _ = _create()
    _run(clock, GIVE_UP + 1800)
    row = Payment.objects.get(pk=p.pk)
    assert row.next_check_at - row.poll_tail_at == timedelta(seconds=TAIL_INTERVAL)
    entered = row.poll_tail_at
    _run(clock, TAIL - 2 * H)
    assert Payment.objects.get(pk=p.pk).next_check_at is not None
    _run(clock, 2 * H + TAIL_INTERVAL + 1800)
    row = Payment.objects.get(pk=p.pk)
    assert row.next_check_at is None
    assert row.poll_gave_up_at - entered >= timedelta(seconds=TAIL)


def test_an_open_payment_an_older_release_stopped_is_taken_into_the_tail(setup, clock, events):
    p, _ = _create()
    clock.advance(GIVE_UP + H)
    Payment.objects.filter(pk=p.pk).update(next_check_at=None)   # stopped at the horizon
    STATE.set_status(p.provider_ref, "succeeded")
    report = payments.poll_payments()
    assert report["tail_checked"] == 1
    row = Payment.objects.get(pk=p.pk)
    assert (row.status, row.needs_review) == ("succeeded", False)
    assert [n for n, _ in _facts(events)] == ["payment.completed"]


def _stopped_in_the_tail_by_an_older_release(clock):
    """A 0.28.0 worker met a row already in the tail and cleared its
    schedule (it does not know ``poll_tail_at``, so the column stays)."""
    p, _ = _create()
    _run(clock, GIVE_UP + 1800)
    assert Payment.objects.get(pk=p.pk).poll_tail_at is not None
    Payment.objects.filter(pk=p.pk).update(next_check_at=None)
    clock.advance(TAIL + 3 * TAIL_INTERVAL)
    return p


def test_a_tail_row_an_older_release_stopped_is_still_measured(setup, clock, events):
    p = _stopped_in_the_tail_by_an_older_release(clock)
    STATE.set_status(p.provider_ref, "succeeded")
    payments.poll_payments()
    row = Payment.objects.get(pk=p.pk)
    assert (row.status, row.needs_review) == ("succeeded", False)
    assert [n for n, _ in _facts(events)] == ["payment.completed"]


def test_a_tail_row_an_older_release_stopped_past_its_end_is_given_up(setup, clock, events):
    p = _stopped_in_the_tail_by_an_older_release(clock)
    payments.poll_payments()
    row = Payment.objects.get(pk=p.pk)
    assert (row.status, row.needs_review, row.review_reason) == ("pending", True, "poll_gave_up")
    assert row.poll_gave_up_at is not None and row.next_check_at is None
    assert len(_facts(events, "payment.needs_review")) == 1
    _run(clock, 3 * TAIL_INTERVAL)
    payments.refresh_payment(Payment.objects.get(pk=p.pk))      # still pending
    assert len(_facts(events, "payment.needs_review")) == 1
    stops = PaymentStatusChange.objects.filter(payment_id=p.pk, reason="poll_gave_up")
    assert stops.count() == 1                         # recorded once, not per look


def test_a_tail_row_an_older_release_stopped_inside_the_tail_is_polled_again(setup, clock):
    p, _ = _create()
    _run(clock, GIVE_UP + 1800)
    Payment.objects.filter(pk=p.pk).update(next_check_at=None)
    clock.advance(TAIL_INTERVAL)
    payments.poll_payments()
    row = Payment.objects.get(pk=p.pk)
    assert row.next_check_at is not None and not row.needs_review


def test_a_resolved_poll_gave_up_is_not_raised_again_by_the_poll(setup, clock, events):
    p, _ = _create()
    _run(clock, GIVE_UP + TAIL + 2 * TAIL_INTERVAL)
    payments.resolve_review(p, actor="ops-1", note="checked at the provider")
    STATE.calls.clear()
    _run(clock, 3 * TAIL_INTERVAL)
    assert not [c for c in STATE.calls if c["op"] == "fetch"]     # a person stopped it
    payments.refresh_payment(Payment.objects.get(pk=p.pk))       # still pending
    row = Payment.objects.get(pk=p.pk)
    assert (row.needs_review, row.poll_gave_up_at) == (False, None)
    assert len(_facts(events, "payment.needs_review")) == 1


def test_a_refund_an_older_release_stopped_flags_its_payment(setup, clock, events):
    p = _paid(clock)
    refund = _refund(p)
    PaymentRefund.objects.filter(pk=refund.pk).update(next_check_at=None,
                                                      last_error=payments.REFUND_POLL_STOPPED)
    STATE.calls.clear()
    payments.poll_payments()
    refund.refresh_from_db()
    assert refund.poll_gave_up_at is not None and refund.status == "pending"
    row = Payment.objects.get(pk=p.pk)
    assert (row.needs_review, row.review_reason) == (True, "poll_gave_up")
    assert not [c for c in STATE.calls if c["op"] == "fetch_refund"]
    _run(clock, 2 * H)
    assert len(_facts(events, "payment.needs_review")) == 1


def test_tail_refunds_share_the_tail_budget(setup, clock):
    first = _paid(clock)
    _refund(first)
    STATE.refund_status = "pending"
    payments.refund_payment(first.pk, idempotency_key="r-2", amount_minor=1000)
    STATE.refund_status = "succeeded"
    _run(clock, GIVE_UP + H)
    PaymentRefund.objects.update(next_check_at=clock() - timedelta(seconds=1))
    _conf(setup, PAYMENT_POLL_TAIL_BATCH=1)
    STATE.calls.clear()
    payments.poll_payments()
    assert len([c for c in STATE.calls if c["op"] == "fetch_refund"]) == 1


def test_without_a_tail_the_horizon_flags_poll_gave_up(setup, clock, events):
    _conf(setup, PAYMENT_POLL_TAIL_SECONDS=0)
    p, _ = _create()
    _run(clock, GIVE_UP + 2 * H)
    row = Payment.objects.get(pk=p.pk)
    assert (row.status, row.review_reason, row.next_check_at) == ("pending", "poll_gave_up", None)


# ─── Refunds: a schedule of their own, and the tail ──────────────────


def _refund(p, status="pending"):
    STATE.refund_status = status
    refund = payments.refund_payment(p.pk, idempotency_key="r-1", amount_minor=1000)
    STATE.refund_status = "succeeded"
    return refund


def test_a_refund_carries_its_next_check_after_its_first_look(setup, clock):
    p = _paid(clock)
    refund = _refund(p)
    assert refund.next_check_at is None               # first look: by its age
    _run(clock, 120)
    refund.refresh_from_db()
    assert refund.status == "pending" and refund.next_check_at > clock()
    looked = refund.next_check_at
    _run(clock, 30)                                   # not due yet: not asked
    refund.refresh_from_db()
    assert refund.next_check_at == looked


@pytest.mark.parametrize("outage", ["cron", "fetch"])
def test_a_refund_paid_out_after_the_horizon_is_recorded(setup, clock, events, outage,
                                                         monkeypatch):
    p = _paid(clock)
    _refund(p)
    _run(clock, 2 * H)
    rid = next(iter(STATE.refunds))
    STATE.set_refund(rid, "succeeded")
    if outage == "cron":
        _run(clock, GIVE_UP + H, cron=False)
        payments.poll_payments()
    else:
        with monkeypatch.context() as m:
            m.setattr(FakeProvider, "fetch_refund", _unavailable)
            _run(clock, GIVE_UP + H)
    _run(clock, TAIL_INTERVAL + 1800)
    assert PaymentRefund.objects.get().status == "succeeded"
    assert len(_facts(events, "payment.refunded")) == 1
    assert not Payment.objects.get(pk=p.pk).needs_review


def test_a_refund_callback_after_the_horizon_then_paid_out_is_recorded(setup, clock, events):
    p = _paid(clock)
    _refund(p)
    _run(clock, GIVE_UP + H)
    rid = next(iter(STATE.refunds))
    payments.handle_callback("fake", body=STATE.refund_notification(rid),
                             headers={SIGNATURE_HEADER: SIGNATURE_OK}, source_ip="192.0.2.10")
    STATE.set_refund(rid, "succeeded")
    _run(clock, TAIL_INTERVAL + 1800)
    assert PaymentRefund.objects.get().status == "succeeded"


def test_a_refund_without_a_final_answer_flags_its_payment(setup, clock, events):
    p = _paid(clock)
    refund = _refund(p)
    _run(clock, GIVE_UP + TAIL + 2 * TAIL_INTERVAL)
    refund.refresh_from_db()
    assert (refund.status, refund.next_check_at, refund.last_error) == ("pending", None, "")
    assert refund.poll_gave_up_at is not None
    row = Payment.objects.get(pk=p.pk)
    assert (row.status, row.needs_review, row.review_reason) == ("succeeded", True, "poll_gave_up")
    assert len(_facts(events, "payment.needs_review")) == 1
    payments.refresh_payment(Payment.objects.get(pk=p.pk))   # the payment's own measurement
    assert Payment.objects.get(pk=p.pk).review_reason == "poll_gave_up"   # the refund owes it
    rid = next(iter(STATE.refunds))
    STATE.set_refund(rid, "succeeded")
    payments.handle_callback("fake", body=STATE.refund_notification(rid),
                             headers={SIGNATURE_HEADER: SIGNATURE_OK}, source_ip="192.0.2.10")
    row = Payment.objects.get(pk=p.pk)
    assert (row.needs_review, PaymentRefund.objects.get().status) == (False, "succeeded")
    cleared = _facts(events, "payment.review_cleared")
    assert [(f["cleared_reason"], f["cleared_by"]) for _, f in cleared] == [
        ("poll_gave_up", "measurement")]


def test_a_refund_with_desk_evidence_flags_desk_unreachable_entering_the_tail(setup, clock,
                                                                             events):
    merchants = dict(setup.STAPEL_BILLING["MERCHANTS"])
    merchants[host.SCOPE_B] = {**merchants[host.SCOPE_B], "desk_ref": "desk-1"}
    _conf(setup, MERCHANTS=dict(merchants))
    p = _paid(clock)
    _refund(p)
    merchants[host.SCOPE_B] = {**merchants[host.SCOPE_B], "desk_ref": "desk-2"}
    _conf(setup, MERCHANTS=dict(merchants))
    _run(clock, GIVE_UP - 1800)
    assert not Payment.objects.get(pk=p.pk).review_reason == "desk_unreachable"
    _run(clock, 2 * H)
    assert Payment.objects.get(pk=p.pk).review_reason == "desk_unreachable"
    refund = PaymentRefund.objects.get()
    assert refund.next_check_at is not None and refund.poll_gave_up_at is None
    _run(clock, 2 * TAIL_INTERVAL)
    review = [f["review_reason"] for _, f in _facts(events, "payment.needs_review")]
    assert review.count("desk_unreachable") == 1
    unreachable = PaymentStatusChange.objects.filter(payment_id=p.pk, reason="desk_unreachable")
    assert unreachable.count() == 1


def test_a_refund_written_before_the_schedule_column_is_polled_by_the_old_rule(setup, clock):
    p = _paid(clock)
    refund = _refund(p)
    PaymentRefund.objects.filter(pk=refund.pk).update(next_check_at=None)
    rid = next(iter(STATE.refunds))
    STATE.set_refund(rid, "succeeded")
    _run(clock, 1800)
    assert PaymentRefund.objects.get().status == "succeeded"


def test_a_refund_stopped_by_an_older_release_stays_stopped(setup, clock):
    p = _paid(clock)
    refund = _refund(p)
    PaymentRefund.objects.filter(pk=refund.pk).update(next_check_at=None,
                                                      last_error=payments.REFUND_POLL_STOPPED)
    STATE.calls.clear()
    _run(clock, 2 * H)
    assert not [c for c in STATE.calls if c["op"] == "fetch_refund"]


def test_an_unsubmitted_refund_past_the_window_flags_poll_gave_up(setup, clock, events):
    p = _paid(clock)
    STATE.fail_next = ["transport"]
    with pytest.raises(payments.PaymentError):
        payments.refund_payment(p.pk, idempotency_key="r-1", amount_minor=1000)
    STATE.fail_next = ["transport"] * 200
    _run(clock, 23 * H + 2 * TAIL_INTERVAL)
    STATE.fail_next = []
    refund = PaymentRefund.objects.get()
    assert (refund.status, refund.next_check_at) == ("pending", None)
    assert Payment.objects.get(pk=p.pk).review_reason == "poll_gave_up"


# ─── Rejected re-submits ─────────────────────────────────────────────


def test_a_rejected_resubmit_of_a_lost_create_is_flagged_not_failed(setup, clock, events):
    STATE.fail_next = ["lost"]
    with pytest.raises(payments.PaymentError):
        _create(key="k-lost")
    p = Payment.objects.get(idempotency_key="k-lost")
    ref = next(iter(STATE.objects))
    clock.advance(120)
    STATE.fail_next = ["reject"]
    payments.poll_payments()
    row = Payment.objects.get(pk=p.pk)
    assert (row.status, row.needs_review, row.review_reason) == ("created", True, "resubmit_rejected")
    assert row.next_check_at is None
    review = _facts(events, "payment.needs_review")
    assert [(f["review_reason"], f["resolution"]) for _, f in review] == [
        ("resubmit_rejected", "manual")]
    assert not _facts(events, "payment.failed")
    assert payments.poll_payments()["due"] == 0       # out of the poll set
    _run(clock, 24 * H)                               # not expired at the bound
    assert Payment.objects.get(pk=p.pk).status == "created"
    assert payments.poll_payments()["due"] == 0       # nor due past it
    assert _create(key="k-lost")[0].status == "created"   # nor by a replay past it
    _callback(ref, payment_id=str(p.pk))              # the object turns up
    row = Payment.objects.get(pk=p.pk)
    assert (row.status, row.needs_review, row.provider_ref) == ("pending", False, ref)
    STATE.set_status(ref, "succeeded")
    _run(clock, 2 * H)
    assert Payment.objects.get(pk=p.pk).status == "succeeded"
    assert [n for n, _ in _facts(events)][-2:] == ["payment.review_cleared", "payment.completed"]


def test_a_rejected_first_submit_still_fails(setup, clock, events):
    STATE.fail_next = ["reject"]
    p, _ = _create(key="k-rej")
    assert Payment.objects.get(pk=p.pk).status == "failed"
    assert [n for n, _ in _facts(events)] == ["payment.failed"]


def test_a_rejected_resend_of_a_lost_refund_is_flagged_not_failed(setup, clock, events):
    p = _paid(clock)
    STATE.fail_next = ["lost"]
    with pytest.raises(payments.PaymentError):
        payments.refund_payment(p.pk, idempotency_key="r-1", amount_minor=1000)
    refund = PaymentRefund.objects.get()
    clock.advance(120)
    STATE.fail_next = ["reject"]
    assert payments.refresh_refund(refund) == payments.REVIEW_RESUBMIT_REJECTED
    refund.refresh_from_db()
    assert (refund.status, refund.next_check_at) == ("pending", None)
    assert refund.poll_gave_up_at is not None
    row = Payment.objects.get(pk=p.pk)
    assert (row.needs_review, row.review_reason) == (True, "resubmit_rejected")
    assert not _facts(events, "payment.refund_failed")
    STATE.calls.clear()
    _run(clock, 4 * H)                                # not re-sent again
    assert not [c for c in STATE.calls if c["op"] == "refund"]


def _refund_left_unsent(setup):
    """The refund row is committed, then the resolver raises on the second
    desk check: nothing was sent, the caller got a 502."""
    from stapel_billing.merchants import settings_merchant_resolver

    calls = []

    def second_call_raises(scope_key):
        calls.append(scope_key)
        if len(calls) == 2:
            raise RuntimeError("resolver backend down")
        return settings_merchant_resolver(scope_key)

    healthy = dict(setup.STAPEL_BILLING)
    _conf(setup, MERCHANT_RESOLVER=second_call_raises)
    with pytest.raises(payments.PaymentError) as exc:
        payments.refund_payment(Payment.objects.get().pk, idempotency_key="r-1",
                                amount_minor=1000)
    assert exc.value.status == 502
    setup.STAPEL_BILLING = healthy
    refund = PaymentRefund.objects.get()
    assert (refund.status, refund.submitted) == ("pending", False)
    assert not [c for c in STATE.calls if c["op"] == "refund"]
    return refund


@pytest.mark.parametrize("path", ["poll", "replay"])
def test_a_rejected_first_send_of_an_unsent_refund_fails_it(setup, clock, events, path):
    p = _paid(clock)
    _refund_left_unsent(setup)
    clock.advance(120)
    STATE.fail_next = ["reject"]
    if path == "poll":
        payments.poll_payments()
    else:
        payments.refund_payment(p.pk, idempotency_key="r-1", amount_minor=1000)
    refund = PaymentRefund.objects.get()
    assert (refund.status, refund.submitted) == ("failed", True)
    assert len(_facts(events, "payment.refund_failed")) == 1
    row = Payment.objects.get(pk=p.pk)
    assert (row.needs_review, row.review_reason) == (False, "")
    again = payments.refund_payment(p.pk, idempotency_key="r-2")      # the amount is free
    assert again.status == "succeeded" and again.amount_minor == p.amount_minor


def test_a_refund_written_by_an_older_release_is_taken_as_sent(setup, clock, events):
    p = _paid(clock)
    _refund_left_unsent(setup)
    PaymentRefund.objects.update(submitted=None)          # 0.28.0 wrote no such fact
    clock.advance(120)
    STATE.fail_next = ["reject"]
    payments.poll_payments()
    refund = PaymentRefund.objects.get()
    assert refund.status == "pending" and refund.poll_gave_up_at is not None
    assert Payment.objects.get(pk=p.pk).review_reason == "resubmit_rejected"
    assert not _facts(events, "payment.refund_failed")


@pytest.mark.parametrize("path", ["poll", "replay"])
def test_an_unsent_refund_is_sent_after_the_idempotence_window(setup, clock, events, path):
    p = _paid(clock)
    _refund_left_unsent(setup)
    clock.advance(payments.RESUBMIT_WINDOW.total_seconds() + H)
    if path == "poll":
        payments.poll_payments()
    else:
        payments.refund_payment(p.pk, idempotency_key="r-1", amount_minor=1000)
    refund = PaymentRefund.objects.get()
    assert (refund.status, refund.submitted) == ("succeeded", True)
    assert not Payment.objects.get(pk=p.pk).needs_review


def test_a_sent_refund_records_it(setup, clock):
    p = _paid(clock)
    STATE.fail_next = ["transport"]
    with pytest.raises(payments.PaymentError):
        payments.refund_payment(p.pk, idempotency_key="r-1", amount_minor=1000)
    assert PaymentRefund.objects.get().submitted is True


def test_a_rejected_replay_of_a_lost_refund_is_flagged_not_failed(setup, clock, events):
    p = _paid(clock)
    STATE.fail_next = ["lost"]
    with pytest.raises(payments.PaymentError):
        payments.refund_payment(p.pk, idempotency_key="r-1", amount_minor=1000)
    STATE.fail_next = ["reject"]
    refund = payments.refund_payment(p.pk, idempotency_key="r-1", amount_minor=1000)
    assert refund.status == "pending"
    assert Payment.objects.get(pk=p.pk).review_reason == "resubmit_rejected"
    assert not _facts(events, "payment.refund_failed")


# ─── The review map ──────────────────────────────────────────────────


def test_the_new_reasons_rank_between_desk_unreachable_and_late_success():
    order = payments.REVIEW_PRECEDENCE
    i = order.index
    assert i("desk_unreachable") + 1 == i("poll_gave_up")
    assert i("poll_gave_up") + 1 == i("resubmit_rejected")
    assert i("resubmit_rejected") + 1 == i("late_success")
    assert payments.REVIEW_RESOLUTION["poll_gave_up"] == "manual"
    assert payments.REVIEW_RESOLUTION["resubmit_rejected"] == "manual"


def test_history_records_who_stopped_polling(setup, clock):
    p, _ = _create()
    _run(clock, GIVE_UP + TAIL + 2 * TAIL_INTERVAL)
    reasons = list(PaymentStatusChange.objects.filter(payment_id=p.pk)
                   .values_list("reason", flat=True))
    assert reasons.count("poll_gave_up") == 1
