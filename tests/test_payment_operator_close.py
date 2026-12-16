"""A person closes a stuck payment: measured first, closed only on a final
"not paid", with a history row naming who closed it and why."""

import pytest

from stapel_billing import payments
from stapel_billing.models import Payment, PaymentStatusChange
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
                 "RESUBMIT_WINDOW"):
        assert name in payments.__all__
