"""How a review ends, and what a host reads without polling.

Every path that clears a payment's review flag emits ``payment.review_cleared``
(``cleared_by``: ``measurement``, ``desk_matched`` or ``operator``). An
operator ends a review with ``payments.resolve_review``: no money moves, no
status changes, the history keeps who and why. ``funds_captured`` says from
the recorded provider state whether the provider took the money;
``resolution`` on ``payment.needs_review`` says whether the reason clears by
itself.
"""

from datetime import timedelta

import pytest
from django.utils import timezone

from stapel_billing import payments
from stapel_billing.models import Payment, PaymentRefund
from stapel_billing.payment_views import payment_to_dto
from stapel_billing.tests import payment_host as host
from stapel_billing.tests.fake_provider import (
    SIGNATURE_HEADER,
    SIGNATURE_OK,
    STATE,
    FakeProvider,
)

DESK_1 = "desk-7f3a91"
DESK_2 = "desk-0c55e2"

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


def _merchants(settings, **scope_b):
    conf = dict(settings.STAPEL_BILLING)
    table = dict(conf["MERCHANTS"])
    table[host.SCOPE_B] = {**table[host.SCOPE_B], **scope_b}
    conf["MERCHANTS"] = table
    settings.STAPEL_BILLING = conf


@pytest.fixture
def setup(settings, db):
    host.reset()
    settings.STAPEL_BILLING = host.billing_settings(settings.STAPEL_BILLING)
    settings.STAPEL_POSTURE = host.PROTOTYPE
    _merchants(settings, desk_ref=DESK_1)
    STATE.reset()
    host.add_invoice("inv-b", scope=host.SCOPE_B)
    return settings


def _create(key="k-1", ref="inv-b"):
    if ref not in host.INVOICES:
        host.add_invoice(ref, scope=host.SCOPE_B)
    payment, _ = payments.create_payment(
        payer_id="u-1", method="sbp", idempotency_key=key,
        items=[{"reference_type": host.REFERENCE_TYPE, "reference_key": ref}],
    )
    return payment


def _callback(ref):
    return payments.handle_callback(
        "fake", body=STATE.notification(ref),
        headers={SIGNATURE_HEADER: SIGNATURE_OK}, source_ip="192.0.2.10",
    )


def _mismatched_success(key="k-1"):
    payment = _create(key)
    STATE.set_status(payment.provider_ref, "succeeded", amount_minor=payment.amount_minor - 1)
    assert _callback(payment.provider_ref) == (200, "review")
    payment.refresh_from_db()
    assert (payment.status, payment.review_reason) == ("succeeded", "amount_mismatch")
    return payment


# ─── resolve_review ──────────────────────────────────────────────────


def test_an_operator_resolves_a_review_without_moving_money(setup, events):
    payment = _mismatched_success()
    before = (payment.status, payment.refunded_minor, payment.status_reason,
              payment.provider_amount_minor)
    events.clear()

    row = payments.resolve_review(payment, actor="staff-7", note="matched the bank statement")

    row.refresh_from_db()
    assert (row.needs_review, row.review_reason) == (False, "")
    assert (row.status, row.refunded_minor, row.status_reason, row.provider_amount_minor) == before
    change = row.status_changes.order_by("-id").first()
    assert (change.reason, change.source, change.applied, change.actor, change.note) == (
        "review_resolved", "operator", False, "staff-7", "matched the bank statement")
    assert (change.from_status, change.to_status) == ("succeeded", "succeeded")
    [(name, body)] = _facts(events)
    assert name == "payment.review_cleared"
    assert (body["cleared_reason"], body["cleared_by"], body["actor"], body["note"]) == (
        "amount_mismatch", "operator", "staff-7", "matched the bank statement")
    assert "needs_review" not in body and body["funds_captured"] is True
    assert len(STATE.ops("refund")) == 0


def test_resolve_review_refuses_when_nothing_is_open(setup, events):
    payment = _create()
    changes = payment.status_changes.count()
    with pytest.raises(payments.ReviewNotOpen):
        payments.resolve_review(payment, actor="staff-7", note="")
    assert payment.status_changes.count() == changes and _facts(events) == []


def test_resolve_review_needs_an_actor(setup, events):
    payment = _mismatched_success()
    with pytest.raises(ValueError):
        payments.resolve_review(payment, actor="  ", note="x")
    payment.refresh_from_db()
    assert payment.needs_review


def test_a_later_contradiction_opens_a_new_episode(setup, events):
    payment = _mismatched_success()
    payments.resolve_review(payment, actor="staff-7", note="ok")
    events.clear()

    assert _callback(payment.provider_ref) == (200, "review")

    payment.refresh_from_db()
    assert (payment.needs_review, payment.review_reason) == (True, "amount_mismatch")
    assert [(n, p["review_reason"]) for n, p in _facts(events)] == [
        ("payment.needs_review", "amount_mismatch")]


def test_resolve_review_clears_the_evidence_every_object_owes(setup, events):
    payment = _create()
    STATE.set_status(payment.provider_ref, "succeeded")
    _callback(payment.provider_ref)
    refund = payments.refund_payment(payment.pk, idempotency_key="r-1", amount_minor=100)
    now = timezone.now()
    PaymentRefund.objects.filter(pk=refund.pk).update(status="pending", desk_changed_at=now)
    Payment.objects.filter(pk=payment.pk).update(
        desk_changed_at=now, needs_review=True, review_reason="desk_unreachable")
    payment.refresh_from_db()

    payments.resolve_review(payment, actor="staff-7", note="refund confirmed in the cabinet")

    payment.refresh_from_db()
    assert (payment.needs_review, payment.desk_changed_at) == (False, None)
    assert PaymentRefund.objects.get(pk=refund.pk).desk_changed_at is None
    assert PaymentRefund.objects.get(pk=refund.pk).status == "pending"


def test_resolving_a_final_rows_remeasurement_takes_it_off_the_poll(setup, events):
    payment = _create()
    STATE.set_status(payment.provider_ref, "succeeded")
    _callback(payment.provider_ref)
    Payment.objects.filter(pk=payment.pk).update(
        desk_changed_at=timezone.now(), next_check_at=timezone.now(),
        last_error="desk_changed", needs_review=True, review_reason="desk_unreachable")

    payments.resolve_review(Payment.objects.get(pk=payment.pk), actor="staff-7", note="")

    payment.refresh_from_db()
    assert (payment.next_check_at, payment.last_error, payment.desk_changed_at) == (None, "", None)


# ─── Automatic clears are facts too ──────────────────────────────────


def _due(payment):
    Payment.objects.filter(pk=payment.pk).update(next_check_at=timezone.now() - timedelta(seconds=1))


def test_a_desk_changed_flag_cleared_by_a_match_is_a_fact(setup, events):
    STATE.fail_next = ["transport"]
    with pytest.raises(payments.PaymentError):
        _create("k-int")
    payment = Payment.objects.get(idempotency_key="k-int")
    _merchants(setup, desk_ref=DESK_2)
    for _ in range(2):
        Payment.objects.filter(pk=payment.pk).update(
            desk_changed_at=timezone.now() - timedelta(seconds=3601),
            last_error="desk_changed", next_check_at=timezone.now() - timedelta(seconds=1))
        payments.poll_payments()
    payment.refresh_from_db()
    assert payment.review_reason == "desk_changed"
    [(_, raised)] = _facts(events, "payment.needs_review")
    assert (raised["resolution"], raised["funds_captured"]) == ("automatic", False)
    events.clear()

    _merchants(setup, desk_ref=DESK_1)
    _due(payment)
    payments.poll_payments()

    cleared = _facts(events, "payment.review_cleared")
    assert [(p["cleared_reason"], p["cleared_by"]) for _, p in cleared] == [
        ("desk_changed", "desk_matched")]
    assert "actor" not in cleared[0][1]


def test_a_desk_unreachable_flag_cleared_by_a_measurement_is_a_fact(setup, events):
    payment = _create()
    _merchants(setup, desk_ref=DESK_2)
    Payment.objects.filter(pk=payment.pk).update(
        created_at=timezone.now() - timedelta(days=4), next_check_at=timezone.now())
    payments.poll_payments()
    payment.refresh_from_db()
    assert payment.review_reason == "desk_unreachable"
    assert payment.poll_tail_at is not None and payment.next_check_at is not None
    [(_, raised)] = _facts(events, "payment.needs_review")
    assert raised["resolution"] == "manual"
    events.clear()

    _merchants(setup, desk_ref=DESK_1)
    STATE.set_status(payment.provider_ref, "succeeded")
    payments.refresh_payment(Payment.objects.get(pk=payment.pk))

    assert [(n, p.get("cleared_reason"), p.get("cleared_by")) for n, p in _facts(events)] == [
        ("payment.review_cleared", "desk_unreachable", "measurement"),
        ("payment.completed", None, None)]


def test_a_refund_measured_through_the_desk_clears_with_a_fact(setup, events):
    payment = _create()
    STATE.set_status(payment.provider_ref, "succeeded")
    _callback(payment.provider_ref)
    STATE.refund_status = "pending"
    refund = payments.refund_payment(payment.pk, idempotency_key="r-1", amount_minor=100)
    PaymentRefund.objects.filter(pk=refund.pk).update(desk_changed_at=timezone.now())
    Payment.objects.filter(pk=payment.pk).update(needs_review=True,
                                                 review_reason="desk_unreachable")
    events.clear()

    assert payments.refresh_refund(PaymentRefund.objects.get(pk=refund.pk)) == "pending"

    assert [(n, p["cleared_reason"], p["cleared_by"], p["funds_captured"])
            for n, p in _facts(events)] == [
        ("payment.review_cleared", "desk_unreachable", "measurement", True)]


def test_a_desk_changed_flag_raised_during_a_fetch_clears_with_a_fact(setup, events):
    """The flag went up while the fetch ran; the measurement ends it."""
    payment = _create()
    STATE.set_status(payment.provider_ref, "succeeded")
    snapshot = FakeProvider()._snapshot(payment.provider_ref)
    Payment.objects.filter(pk=payment.pk).update(needs_review=True, review_reason="desk_changed")

    assert payments.apply_snapshot(payment.pk, snapshot, source="poll") == "applied"

    assert [(n, p.get("cleared_by")) for n, p in _facts(events)] == [
        ("payment.review_cleared", "measurement"), ("payment.completed", None)]
    assert "review_reason" not in _facts(events)[1][1]


# ─── funds_captured and resolution ───────────────────────────────────


def test_funds_captured_follows_the_measured_success(setup, events):
    paid = _create("k-paid")
    STATE.set_status(paid.provider_ref, "succeeded")
    _callback(paid.provider_ref)
    declined = _create("k-declined", ref="inv-c")
    STATE.set_status(declined.provider_ref, "failed", reason="general_decline")
    _callback(declined.provider_ref)

    by_name = {n: p for n, p in _facts(events)}
    assert by_name["payment.completed"]["funds_captured"] is True
    assert by_name["payment.failed"]["funds_captured"] is False
    assert payment_to_dto(Payment.objects.get(pk=paid.pk)).funds_captured is True
    assert payment_to_dto(Payment.objects.get(pk=declined.pk)).funds_captured is False


def test_a_success_in_review_says_the_money_is_at_the_provider(setup, events):
    payment = _mismatched_success()
    [(_, body)] = _facts(events, "payment.needs_review")
    assert (body["review_reason"], body["resolution"], body["funds_captured"]) == (
        "amount_mismatch", "manual", True)
    assert payment_to_dto(Payment.objects.get(pk=payment.pk)).funds_captured is True


def test_money_held_for_capture_is_not_captured(setup, events, settings):
    payment = _create()
    STATE.set_status(payment.provider_ref, "pending", held=True,
                     amount_minor=payment.amount_minor + 5)
    _callback(payment.provider_ref)
    [(_, body)] = _facts(events, "payment.needs_review")
    assert (body["review_reason"], body["funds_captured"]) == ("held_amount_mismatch", False)


def test_every_review_reason_declares_its_resolution():
    assert set(payments.REVIEW_RESOLUTION) == set(payments.REVIEW_PRECEDENCE)
    assert {r for r, how in payments.REVIEW_RESOLUTION.items() if how == "automatic"} == {
        "desk_changed"}
