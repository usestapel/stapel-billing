"""One open-or-paid payment per reference: the reference claim.

A reference type that does not allow repeat payments is CLAIMED by the
payment that pays it (``PaymentReferenceClaim``, unique per reference),
in the transaction that inserts the payment. A second payment for the
same reference is refused with ``409 reference_not_payable`` and
``data.reason`` ``payment_in_progress`` (the holder is open) or ``paid``
(the holder succeeded and is not fully refunded). The claim is released
when its payment ends unpaid or is refunded in full; a claim whose holder
ended without releasing it (a row written by an older release) is
collected when somebody else needs the reference.

The race tests need a real server (``STAPEL_TEST_DATABASE_URL``): SQLite
serialises writers and ignores ``SELECT ... FOR UPDATE``, and an
``IntegrityError`` there does not abort the transaction, so it can show
neither the race nor a missing savepoint.
"""

import os
import threading
import time
from datetime import timedelta

import pytest
from django.db import IntegrityError, connection, connections
from django.utils import timezone

from stapel_billing import models, payments
from stapel_billing.models import Payment, PaymentItem
from stapel_billing.tests import payment_host as host
from stapel_billing.tests.fake_provider import SIGNATURE_HEADER, SIGNATURE_OK, STATE

REPEATABLE = "acme.donation"


def _settings(settings):
    host.reset()
    STATE.reset()
    base = host.billing_settings(settings.STAPEL_BILLING, provider_b="fake")
    base["REFERENCE_TYPES"] = {
        **base["REFERENCE_TYPES"],
        REPEATABLE: {"quote_callable": "stapel_billing.tests.payment_host.quote",
                     "allow_repeat_payments": True},
    }
    settings.STAPEL_BILLING = base
    settings.STAPEL_POSTURE = host.LIVE


@pytest.fixture
def setup(settings, db):
    _settings(settings)
    return settings


def _claims():
    return models.PaymentReferenceClaim.objects


def _create(payer="u-1", keys=("inv-1",), key="k-1", ref_type=host.REFERENCE_TYPE):
    return payments.create_payment(
        payer_id=payer,
        items=[{"reference_type": ref_type, "reference_key": k} for k in keys],
        method="sbp", idempotency_key=key,
    )


def _refused(**kw) -> str:
    with pytest.raises(payments.PaymentError) as exc:
        _create(**kw)
    assert exc.value.status == 409
    assert exc.value.key == "error.409.reference_not_payable"
    return exc.value.data["reason"]


def _callback(ref):
    return payments.handle_callback("fake", body=STATE.notification(ref),
                                    headers={SIGNATURE_HEADER: SIGNATURE_OK},
                                    source_ip="192.0.2.10")


def _settle(payment, status):
    STATE.set_status(payment.provider_ref, status)
    _callback(payment.provider_ref)
    payment.refresh_from_db()
    assert payment.status == status


def _held_by(payment, key="inv-1") -> bool:
    return _claims().filter(reference_type=host.REFERENCE_TYPE, reference_key=key,
                            payment=payment).exists()


# ─── Refused while another payment holds the reference ───────────────


def test_a_second_payer_is_refused_while_the_first_payment_is_open(setup):
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    first, _ = _create(payer="u-1", key="k-a")
    assert first.status == "pending"
    assert _refused(payer="u-2", key="k-b") == "payment_in_progress"
    assert list(Payment.objects.values_list("pk", flat=True)) == [first.pk]
    assert _held_by(first)


def test_the_same_payer_with_a_new_key_is_refused_too(setup):
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    _create(payer="u-1", key="k-a")
    assert _refused(payer="u-1", key="k-b") == "payment_in_progress"


def test_a_paid_reference_is_refused_as_paid(setup):
    """The host's quote has not caught up yet (it still answers payable)."""
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    first, _ = _create(payer="u-1", key="k-a")
    _settle(first, "succeeded")
    assert _refused(payer="u-2", key="k-b") == "paid"
    assert Payment.objects.count() == 1


def test_the_same_payers_replay_answers_with_the_same_payment(setup):
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    first, created = _create(payer="u-1", key="k-a")
    again, created_again = _create(payer="u-1", key="k-a")
    assert created and not created_again
    assert again.pk == first.pk
    assert _claims().count() == 1


def test_a_multi_item_payment_claims_every_item_or_none(setup):
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    host.add_invoice("inv-2", scope=host.SCOPE_B)
    first, _ = _create(payer="u-1", keys=("inv-2",), key="k-a")
    assert _refused(payer="u-2", keys=("inv-1", "inv-2"), key="k-b") == "payment_in_progress"
    assert set(_claims().values_list("reference_key", "payment_id")) == {("inv-2", first.pk)}
    alone, _ = _create(payer="u-2", keys=("inv-1",), key="k-c")
    assert _held_by(alone, "inv-1")


def test_a_type_that_allows_repeats_is_never_claimed(setup):
    host.add_invoice("don-1", scope=host.SCOPE_B)
    a, _ = _create(payer="u-1", keys=("don-1",), key="k-a", ref_type=REPEATABLE)
    b, _ = _create(payer="u-2", keys=("don-1",), key="k-b", ref_type=REPEATABLE)
    assert a.pk != b.pk
    assert _claims().count() == 0


def test_the_refusal_reaches_the_client_with_its_reason(setup):
    from django.contrib.auth import get_user_model
    from rest_framework.test import APIClient

    host.add_invoice("inv-1", scope=host.SCOPE_B)
    _create(payer="u-1", key="k-a")
    user = get_user_model().objects.create_user(username="second", password="pw")
    client = APIClient()
    client.force_authenticate(user=user)
    body = {"items": [{"reference_type": host.REFERENCE_TYPE, "reference_key": "inv-1"}],
            "method": "sbp", "idempotency_key": "k-http"}
    resp = client.post("/billing/api/v1/payments", body, format="json")
    assert resp.status_code == 409
    assert resp.json()["localizable_error"] == "error.409.reference_not_payable"
    assert resp.json()["params"]["reason"] == "payment_in_progress"
    assert resp.json()["params"]["reference_key"] == "inv-1"


# ─── Released when the payment ends unpaid or is refunded in full ────


@pytest.mark.parametrize("status", ["failed", "cancelled", "expired"])
def test_a_payment_that_ends_unpaid_releases_the_reference(setup, status):
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    first, _ = _create(payer="u-1", key="k-a")
    _settle(first, status)
    assert not _claims().exists()
    second, created = _create(payer="u-2", key="k-b")
    assert created and _held_by(second)


def test_an_intent_the_provider_refused_releases_the_reference(setup):
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    STATE.fail_next = ["reject"]
    first, _ = _create(payer="u-1", key="k-a")
    assert first.status == "failed"
    assert not _claims().exists()


def test_an_intent_expired_at_its_bound_releases_the_reference(setup):
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    STATE.fail_next = ["transport"]
    with pytest.raises(payments.PaymentError):
        _create(payer="u-1", key="k-a")
    first = Payment.objects.get()
    assert _held_by(first)
    Payment.objects.update(created_at=timezone.now() - timedelta(hours=25), next_check_at=None)
    again, _ = _create(payer="u-1", key="k-a")
    assert (again.pk, again.status) == (first.pk, "expired")
    assert not _claims().exists()


def test_a_full_refund_releases_the_reference(setup):
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    first, _ = _create(payer="u-1", key="k-a")
    _settle(first, "succeeded")
    payments.refund_payment(first.id, idempotency_key="r-1")
    first.refresh_from_db()
    assert first.refunded_minor == first.amount_minor
    assert not _claims().exists()
    second, created = _create(payer="u-2", key="k-b")
    assert created and _held_by(second)


def test_a_partial_refund_keeps_the_reference_paid(setup):
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    first, _ = _create(payer="u-1", key="k-a")
    _settle(first, "succeeded")
    payments.refund_payment(first.id, idempotency_key="r-1", amount_minor=100000)
    first.refresh_from_db()
    assert 0 < first.refunded_minor < first.amount_minor
    assert _held_by(first)
    assert _refused(payer="u-2", key="k-b") == "paid"


def test_partial_refunds_that_add_up_release_on_the_last_one(setup):
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    first, _ = _create(payer="u-1", key="k-a")
    _settle(first, "succeeded")
    payments.refund_payment(first.id, idempotency_key="r-1", amount_minor=150000)
    assert _held_by(first)
    payments.refund_payment(first.id, idempotency_key="r-2", amount_minor=300000)
    assert not _claims().exists()


def test_releasing_a_payment_without_a_claim_is_a_no_op(setup):
    """A row an older release wrote has no claim; ending it must not fail."""
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    first, _ = _create(payer="u-1", key="k-a")
    _claims().all().delete()
    _settle(first, "failed")
    assert not _claims().exists()


def test_a_release_never_takes_another_payments_claim(setup):
    """The old holder ended unpaid without releasing (an older pod), a new
    payment collected the reference, then the old one turned out paid
    after all and was refunded in full: the new payment keeps its claim."""
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    old, _ = _create(payer="u-1", key="k-a")
    Payment.objects.filter(pk=old.pk).update(status="failed", finished_at=timezone.now())
    new, created = _create(payer="u-2", key="k-b")
    assert created and _held_by(new)
    Payment.objects.filter(pk=old.pk).update(status="succeeded", succeeded_at=timezone.now())
    payments.refund_payment(old.id, idempotency_key="r-1")
    old.refresh_from_db()
    assert old.refunded_minor == old.amount_minor
    assert _held_by(new)


# ─── A claim its holder never released is collected ──────────────────


@pytest.mark.parametrize("status,refunded", [("failed", 0), ("cancelled", 0), ("expired", 0),
                                              ("succeeded", 450000)])
def test_a_stale_claim_is_collected_by_the_next_payer(setup, status, refunded):
    """An older release ended the holder without releasing its claim."""
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    old, _ = _create(payer="u-1", key="k-a")
    Payment.objects.filter(pk=old.pk).update(status=status, refunded_minor=refunded)
    assert _held_by(old)
    new, created = _create(payer="u-2", key="k-b")
    assert created and new.pk != old.pk
    assert _held_by(new) and not _held_by(old)
    assert _claims().count() == 1


def test_a_partially_refunded_holder_is_not_collected(setup):
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    old, _ = _create(payer="u-1", key="k-a")
    Payment.objects.filter(pk=old.pk).update(status="succeeded", refunded_minor=1)
    assert _refused(payer="u-2", key="k-b") == "paid"
    assert _held_by(old)


def test_the_claim_is_retried_exactly_once(setup, monkeypatch):
    """A second conflict after collecting is a refusal, not a loop."""
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    attempts = []

    def always_taken(payment, ref_type, ref_key):
        attempts.append((ref_type, ref_key))
        raise IntegrityError("taken again")

    monkeypatch.setattr(payments, "_insert_claim", always_taken)
    monkeypatch.setattr(payments, "_claim_holder_verdict", lambda ref_type, ref_key, **kw: "")
    assert _refused(payer="u-2", key="k-b") == "payment_in_progress"
    assert len(attempts) == 2
    assert Payment.objects.count() == 0


# ─── A paid payment keeps its reference, whoever holds the claim ─────


def _expired_with_object(payer="u-1", key="k-a", keys=("inv-1",)):
    """The create's answer was lost and the intent expired at its bound
    (``provider_unconfirmed``): its claim is released, its provider object
    exists and names it."""
    STATE.fail_next = ["lost"]
    with pytest.raises(payments.PaymentError):
        _create(payer=payer, key=key, keys=keys)
    first = Payment.objects.get(idempotency_key=key)
    Payment.objects.filter(pk=first.pk).update(
        created_at=timezone.now() - timedelta(hours=25), next_check_at=None)
    again, _ = _create(payer=payer, key=key, keys=keys)
    assert (again.pk, again.status, again.provider_ref) == (first.pk, "expired", "")
    assert not _held_by(first)
    [ref] = [r for r, o in STATE.objects.items() if o["payment_id"] == str(first.pk)]
    return first, ref


def _late_success(payment, ref, **kw):
    STATE.set_status(ref, "succeeded", **kw)
    payments.handle_callback("fake", body=STATE.notification(ref, payment_id=str(payment.pk)),
                             headers={SIGNATURE_HEADER: SIGNATURE_OK}, source_ip="192.0.2.10")
    payment.refresh_from_db()
    assert payment.status == "succeeded"


def test_a_late_success_takes_its_reference_back(setup):
    """The reviewer's case: A expired, its claim released, then A was paid
    after all. The next payer must meet a paid reference, not a free one."""
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    a, ref = _expired_with_object()
    _late_success(a, ref)
    assert a.review_reason == "late_success"
    assert _held_by(a)
    assert _refused(payer="u-3", key="k-c") == "paid"
    assert Payment.objects.count() == 1


def test_a_late_success_leaves_a_reference_another_payment_took(setup):
    """B took the reference while A stood expired; A's money turns up. B
    keeps the claim, and A is flagged for a person."""
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    a, ref = _expired_with_object()
    b, created = _create(payer="u-2", key="k-b")
    assert created and _held_by(b)
    _late_success(a, ref)
    assert _held_by(b) and not _held_by(a)
    assert (a.needs_review, a.review_reason) == (True, "late_success")
    _settle(b, "succeeded")
    b.refresh_from_db()
    assert (b.needs_review, b.review_reason) == (True, "repeat_reference_payment")


def test_a_late_success_that_kept_its_claim_keeps_it_quietly(setup, caplog):
    """An older pod ended A without releasing its claim; A's late success
    finds its own claim and reports no conflict."""
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    STATE.fail_next = ["lost"]
    with pytest.raises(payments.PaymentError):
        _create(payer="u-1", key="k-a")
    a = Payment.objects.get()
    Payment.objects.filter(pk=a.pk).update(status="expired", finished_at=timezone.now())
    assert _held_by(a)
    [ref] = list(STATE.objects)
    with caplog.at_level("ERROR", logger="stapel_billing.payments"):
        _late_success(a, ref)
    assert _held_by(a) and _claims().count() == 1
    assert "held by another payment" not in caplog.text


def test_the_holder_verdict_counts_a_paid_payment_that_holds_no_claim(setup):
    """The verdict on a conflict: the holder ended, but another payment for
    the reference is paid — the reference is paid and the stale claim stays."""
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    paid, _ = _create(payer="u-1", key="k-a")
    _settle(paid, "succeeded")
    _claims().all().delete()
    stale = Payment.objects.create(
        payer_id="u-9", scope_key=host.SCOPE_B, provider="fake", method="sbp", currency="RUB",
        amount_minor=450000, idempotency_key="k-z", request_fingerprint="x", status="failed")
    _claims().create(reference_type=host.REFERENCE_TYPE, reference_key="inv-1", payment=stale)
    assert payments._claim_holder_verdict(host.REFERENCE_TYPE, "inv-1") == "paid"
    assert _held_by(stale)
    Payment.objects.filter(pk=paid.pk).update(refunded_minor=450000)
    assert payments._claim_holder_verdict(host.REFERENCE_TYPE, "inv-1") == ""
    assert not _claims().exists()


def test_a_late_success_collects_a_claim_its_holder_never_released(setup):
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    a, ref = _expired_with_object()
    b, _ = _create(payer="u-2", key="k-b")
    Payment.objects.filter(pk=b.pk).update(status="failed")             # an older pod
    _late_success(a, ref)
    assert _held_by(a) and not _held_by(b)


@pytest.mark.parametrize("refunded,refused", [(0, "paid"), (1, "paid"), (450000, None)])
def test_a_paid_payment_without_a_claim_still_refuses(setup, refunded, refused):
    """Paid before the claim existed (or its claim was lost): a reference
    with a succeeded payment not refunded in full is paid, claim or not."""
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    old, _ = _create(payer="u-1", key="k-a")
    _settle(old, "succeeded")
    Payment.objects.filter(pk=old.pk).update(refunded_minor=refunded)
    _claims().all().delete()
    if refused:
        assert _refused(payer="u-2", key="k-b") == refused
        assert not _claims().exists()
    else:
        second, created = _create(payer="u-2", key="k-b")
        assert created and _held_by(second)


def test_a_paid_payment_refuses_although_an_ended_one_holds_the_claim(setup):
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    paid, _ = _create(payer="u-1", key="k-a")
    _settle(paid, "succeeded")
    _claims().all().delete()
    stale = Payment.objects.create(
        payer_id="u-9", scope_key=host.SCOPE_B, provider="fake", method="sbp", currency="RUB",
        amount_minor=450000, idempotency_key="k-z", request_fingerprint="x", status="failed")
    _claims().create(reference_type=host.REFERENCE_TYPE, reference_key="inv-1", payment=stale)
    assert _refused(payer="u-2", key="k-b") == "paid"


def test_an_overpaid_payment_keeps_its_reference_until_the_captured_sum_is_back(setup):
    """The provider took more than asked (amount_mismatch): refunding the
    asked sum leaves money with the reference; only the captured sum
    releases it."""
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    first, _ = _create(payer="u-1", key="k-a")
    STATE.set_status(first.provider_ref, "succeeded", amount_minor=500000)
    _callback(first.provider_ref)
    first.refresh_from_db()
    assert (first.status, first.provider_amount_minor) == ("succeeded", 500000)
    payments.refund_payment(first.id, idempotency_key="r-1", amount_minor=450000)
    first.refresh_from_db()
    assert first.refunded_minor == 450000
    assert _held_by(first)
    assert _refused(payer="u-2", key="k-b") == "paid"
    _claims().all().delete()                                    # paid without a claim, too
    assert _refused(payer="u-2", key="k-b") == "paid"
    payments.refund_payment(first.id, idempotency_key="r-2", amount_minor=50000)
    assert not _claims().exists()
    second, created = _create(payer="u-2", key="k-c")
    assert created


# ─── Claims for payments written before the upgrade ──────────────────


def _backfill(*args):
    from io import StringIO

    from django.core.management import call_command

    out = StringIO()
    call_command("billing_backfill_reference_claims", *args, stdout=out)
    return out.getvalue()


def test_the_backfill_claims_open_payments_written_before_the_upgrade(setup):
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    host.add_invoice("inv-2", scope=host.SCOPE_B)
    host.add_invoice("don-1", scope=host.SCOPE_B)
    open_one, _ = _create(payer="u-1", keys=("inv-1", "inv-2"), key="k-a")
    gone, _ = _create(payer="u-2", keys=("don-1",), key="k-d", ref_type=REPEATABLE)
    _claims().all().delete()
    out = _backfill()
    assert set(_claims().values_list("reference_key", "payment_id")) == {
        ("inv-1", open_one.pk), ("inv-2", open_one.pk)}
    assert "claimed 2" in out
    assert _refused(payer="u-3", key="k-c") == "payment_in_progress"
    assert _backfill().count("claimed 0") == 1                         # a rerun changes nothing
    assert _claims().count() == 2


def test_the_backfill_leaves_paid_and_ended_payments_unclaimed(setup):
    """A paid payment needs no claim (the reference is refused as paid
    from the payment itself); an ended one must not hold its reference."""
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    host.add_invoice("inv-2", scope=host.SCOPE_B)
    paid, _ = _create(payer="u-1", key="k-a")
    _settle(paid, "succeeded")
    ended, _ = _create(payer="u-2", keys=("inv-2",), key="k-b")
    _settle(ended, "failed")
    _claims().all().delete()
    assert "claimed 0" in _backfill()
    assert not _claims().exists()
    assert _refused(payer="u-3", key="k-c") == "paid"


def test_the_backfill_gives_a_contested_reference_to_the_oldest_open_payment(setup):
    """Two open payments for one reference from before the upgrade: the
    oldest gets the claim, the other is reported and left as it is."""
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    older, _ = _create(payer="u-1", key="k-a")
    _claims().all().delete()
    newer, _ = _create(payer="u-2", key="k-b")
    _claims().all().delete()
    Payment.objects.filter(pk=older.pk).update(created_at=timezone.now() - timedelta(hours=1))
    out = _backfill()
    assert _held_by(older) and not _held_by(newer)
    assert str(newer.pk) in out and "contested 1" in out
    assert "contested 1" in _backfill() and _claims().count() == 1


def test_the_backfill_survives_a_claim_taken_meanwhile(setup, monkeypatch):
    """The backfill's INSERT meets a conflicting claim: the conflict is
    reported and the backfill goes on with the next payment. Its INSERT
    runs in a savepoint: without one, Postgres aborts the whole run (and
    SQLite keeps the half-written conflict)."""
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    host.add_invoice("inv-2", scope=host.SCOPE_B)
    host.add_invoice("inv-3", scope=host.SCOPE_B)
    first, _ = _create(payer="u-1", keys=("inv-1", "inv-3"), key="k-a")
    later, _ = _create(payer="u-2", keys=("inv-2",), key="k-b")
    _claims().all().delete()
    other = Payment.objects.create(
        payer_id="u-9", scope_key=host.SCOPE_B, provider="fake", method="sbp", currency="RUB",
        amount_minor=450000, idempotency_key="k-z", request_fingerprint="x")
    real = payments._insert_claim

    def racing(payment, ref_type, ref_key):
        if payment.pk == first.pk and ref_key == "inv-1":
            _claims().create(reference_type=ref_type, reference_key=ref_key, payment=other)
        return real(payment, ref_type, ref_key)

    Payment.objects.filter(pk=later.pk).update(created_at=timezone.now() + timedelta(seconds=1))
    monkeypatch.setattr(payments, "_insert_claim", racing)
    out = _backfill()
    assert "claimed it meanwhile" in out and "claimed 2, contested 1" in out
    assert set(_claims().values_list("reference_key", "payment_id")) == {
        ("inv-3", first.pk), ("inv-2", later.pk)}


def test_the_backfill_rechecks_a_payment_that_ended_meanwhile(setup, monkeypatch):
    """The payment is read again under its row lock: one that ended after the
    backfill listed it is not claimed."""
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    host.add_invoice("inv-2", scope=host.SCOPE_B)
    first, _ = _create(payer="u-1", key="k-a")
    later, _ = _create(payer="u-2", keys=("inv-2",), key="k-b")
    Payment.objects.filter(pk=later.pk).update(created_at=timezone.now() + timedelta(seconds=1))
    _claims().all().delete()
    real = payments._insert_claim

    def ending_the_other(payment, ref_type, ref_key):
        Payment.objects.filter(pk=later.pk).update(status="failed")
        return real(payment, ref_type, ref_key)

    monkeypatch.setattr(payments, "_insert_claim", ending_the_other)
    assert "claimed 1, contested 0" in _backfill()
    assert _held_by(first) and not _held_by(later, "inv-2")


def test_the_backfill_dry_run_writes_nothing(setup):
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    _create(payer="u-1", key="k-a")
    _claims().all().delete()
    assert "claimed 1" in _backfill("--dry-run")
    assert not _claims().exists()


# ─── The schema ──────────────────────────────────────────────────────


def test_the_claim_is_unique_per_reference(setup):
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    first, _ = _create(payer="u-1", key="k-a")
    other = Payment.objects.create(
        payer_id="u-9", scope_key=host.SCOPE_B, provider="fake", method="sbp", currency="RUB",
        amount_minor=1, idempotency_key="k-z", request_fingerprint="x")
    with pytest.raises(IntegrityError):
        _claims().create(reference_type=host.REFERENCE_TYPE, reference_key="inv-1", payment=other)


def test_an_older_release_still_inserts_a_payment_without_a_claim(setup):
    """N-1: a 0.28.x pod writes payments and items and knows no claim."""
    p = Payment.objects.create(
        payer_id="u-9", scope_key=host.SCOPE_B, provider="fake", method="sbp", currency="RUB",
        amount_minor=1, idempotency_key="k-z", request_fingerprint="x")
    PaymentItem.objects.create(payment=p, reference_type=host.REFERENCE_TYPE,
                               reference_key="inv-1", amount_minor=1)
    assert not _claims().exists()


# ─── Concurrency (PostgreSQL) ─────────────────────────────────────────

needs_postgres = pytest.mark.skipif(
    not os.environ.get("STAPEL_TEST_DATABASE_URL"),
    reason="needs a real Postgres: set STAPEL_TEST_DATABASE_URL",
)


def _run_together(fns, timeout=20):
    """Start every fn at once, each on its own connection; return results/errors."""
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


def _both_inside_the_insert(monkeypatch):
    """Hold each create at the claim INSERT until both have inserted their
    payment row: both transactions are open when the claims collide."""
    gate = threading.Barrier(2)
    real = getattr(payments, "_insert_claim", None)
    if real is None:
        return  # nothing to stage: the creates still start together

    def staged(payment, ref_type, ref_key):
        try:
            gate.wait(timeout=3)
        except threading.BrokenBarrierError:
            pass  # the retry after a collected claim passes alone
        return real(payment, ref_type, ref_key)

    monkeypatch.setattr(payments, "_insert_claim", staged)


def _one_winner(results, errors, reason):
    won = [r for r in results if r is not None]
    lost = [e for e in errors if e is not None]
    assert len(won) == 1 and len(lost) == 1, (results, errors)
    assert isinstance(lost[0], payments.PaymentError), repr(lost[0])
    assert (lost[0].status, lost[0].key) == (409, "error.409.reference_not_payable")
    assert lost[0].data["reason"] == reason
    payment, created = won[0]
    assert created
    assert _held_by(payment)
    return payment


@needs_postgres
@pytest.mark.django_db(transaction=True)
def test_two_payers_racing_for_one_reference_one_wins(settings, monkeypatch):
    assert connection.vendor == "postgresql"
    _settings(settings)
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    _both_inside_the_insert(monkeypatch)
    results, errors = _run_together([
        lambda: _create(payer="u-1", key="k-a"),
        lambda: _create(payer="u-2", key="k-b"),
    ])
    _one_winner(results, errors, "payment_in_progress")
    assert Payment.objects.count() == 1
    assert len(STATE.ops("create")) == 1


@needs_postgres
@pytest.mark.django_db(transaction=True)
def test_two_payers_racing_for_a_stale_claim_one_wins(settings, monkeypatch):
    """Both find the claim of an ended holder; one collects it, the other
    waits on the holder's lock and then loses to the collector's claim."""
    assert connection.vendor == "postgresql"
    _settings(settings)
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    old, _ = _create(payer="u-0", key="k-0")
    Payment.objects.filter(pk=old.pk).update(status="failed")
    _both_inside_the_insert(monkeypatch)
    results, errors = _run_together([
        lambda: _create(payer="u-1", key="k-a"),
        lambda: _create(payer="u-2", key="k-b"),
    ])
    winner = _one_winner(results, errors, "payment_in_progress")
    assert Payment.objects.exclude(pk=old.pk).count() == 1
    assert not _held_by(old) and _claims().count() == 1
    assert winner.pk != old.pk


@needs_postgres
@pytest.mark.django_db(transaction=True)
def test_the_holder_is_decided_after_its_lock_not_before(settings):
    """The holder ended unpaid without releasing its claim, and money is
    being applied to it right now (a late success, under its row lock).
    The next payer waits for that lock and then finds the reference paid;
    reading the row without the lock would collect the claim of a payment
    that is about to be paid."""
    assert connection.vendor == "postgresql"
    _settings(settings)
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    old, _ = _create(payer="u-0", key="k-0")
    Payment.objects.filter(pk=old.pk).update(status="failed")
    locked, done = threading.Event(), threading.Event()

    def late_success():
        from django.db import transaction

        with transaction.atomic():
            Payment.objects.select_for_update().get(pk=old.pk)
            Payment.objects.filter(pk=old.pk).update(status="succeeded")
            locked.set()
            done.wait(timeout=1.5)
        return "committed"

    def next_payer():
        assert locked.wait(timeout=10)
        try:
            return _create(payer="u-1", key="k-a")
        finally:
            done.set()

    results, errors = _run_together([late_success, next_payer])
    assert results[0] == "committed" and errors[0] is None
    assert isinstance(errors[1], payments.PaymentError), (results, errors)
    assert errors[1].data["reason"] == "paid"
    assert _held_by(old) and Payment.objects.count() == 1


@needs_postgres
@pytest.mark.django_db(transaction=True)
def test_a_paid_holder_refuses_on_postgres_and_the_transaction_survives(settings):
    """The conflict is answered from inside the same transaction: without a
    savepoint around the INSERT, Postgres refuses every statement after it."""
    assert connection.vendor == "postgresql"
    _settings(settings)
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    first, _ = _create(payer="u-1", key="k-a")
    _settle(first, "succeeded")
    assert _refused(payer="u-2", key="k-b") == "paid"
    Payment.objects.filter(pk=first.pk).update(status="expired")
    second, created = _create(payer="u-2", key="k-c")
    assert created and _held_by(second)


@needs_postgres
@pytest.mark.django_db(transaction=True)
def test_the_same_payers_racing_replays_get_one_payment(settings):
    assert connection.vendor == "postgresql"
    _settings(settings)
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    results, errors = _run_together([
        lambda: _create(payer="u-1", key="k-a"),
        lambda: _create(payer="u-1", key="k-a"),
    ])
    assert errors == [None, None], errors
    assert len({p.pk for p, _ in results}) == 1
    assert sorted(created for _, created in results) == [False, True]
    assert _claims().count() == 1


@needs_postgres
@pytest.mark.django_db(transaction=True)
def test_a_late_success_and_the_next_payer_race_for_the_reference(settings, monkeypatch):
    """A's money is applied (its row locked, its claim taken back, not yet
    committed) while the next payer inserts its claim. The next payer's
    INSERT waits on A's uncommitted claim, then meets A paid."""
    assert connection.vendor == "postgresql"
    _settings(settings)
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    a, ref = _expired_with_object()
    STATE.set_status(ref, "succeeded")
    reclaimed = threading.Event()
    real = payments._insert_claim

    def staged(payment, ref_type, ref_key):
        out = real(payment, ref_type, ref_key)
        if str(payment.pk) == str(a.pk):
            reclaimed.set()
            time.sleep(0.8)                          # the next payer is waiting by now
        return out

    monkeypatch.setattr(payments, "_insert_claim", staged)

    def late():
        payments.handle_callback("fake", body=STATE.notification(ref, payment_id=str(a.pk)),
                                 headers={SIGNATURE_HEADER: SIGNATURE_OK},
                                 source_ip="192.0.2.10")
        return "applied"

    def next_payer():
        assert reclaimed.wait(timeout=10)
        return _create(payer="u-3", key="k-c")

    results, errors = _run_together([late, next_payer])
    assert results[0] == "applied" and errors[0] is None, (results, errors)
    assert isinstance(errors[1], payments.PaymentError), (results, errors)
    assert errors[1].data["reason"] == "paid"
    a.refresh_from_db()
    assert a.status == "succeeded" and _held_by(a)
    assert Payment.objects.count() == 1


# ─── A late success and a two-reference create wait on each other ────


def _deadlock_stage(monkeypatch, settings, *, a_deadlock, x_deadlock, lock_timeout_ms=None):
    """A (inv-1, inv-2) expired and is paid late; H holds inv-2 and is open;
    X creates (inv-1, inv-2). X claims inv-1 and stops until A, which has
    locked its peers (A and H), waits on X's uncommitted inv-1 claim. X then
    meets inv-2 held and locks H for the verdict, which A holds: a cycle.
    Each session's ``deadlock_timeout`` decides who looks first."""
    _settings(settings)
    if lock_timeout_ms is not None:
        settings.STAPEL_BILLING = {**settings.STAPEL_BILLING,
                                   "PAYMENT_CLAIM_LOCK_TIMEOUT_MS": lock_timeout_ms}
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    host.add_invoice("inv-2", scope=host.SCOPE_B)
    a, ref = _expired_with_object(keys=("inv-1", "inv-2"))
    h, _ = _create(payer="u-2", key="k-h", keys=("inv-2",))
    assert h.status == "pending" and _held_by(h, "inv-2")
    STATE.set_status(ref, "succeeded")
    real = payments._insert_claim

    def a_waits_on_a_lock():
        deadline = time.monotonic() + 10
        with connection.cursor() as cur:
            while time.monotonic() < deadline:
                cur.execute("SELECT count(*) FROM pg_stat_activity "
                            "WHERE wait_event_type = 'Lock' AND datname = current_database()")
                if cur.fetchone()[0]:
                    return
                time.sleep(0.02)
        raise AssertionError("A never waited on X's claim")

    x_claimed = threading.Event()

    def staged(payment, ref_type, ref_key):
        out = real(payment, ref_type, ref_key)
        if payment.payer_id == "u-3" and ref_key == "inv-1":
            x_claimed.set()
            a_waits_on_a_lock()
        return out

    monkeypatch.setattr(payments, "_insert_claim", staged)

    def session(timeout):
        with connection.cursor() as cur:
            cur.execute(f"SET deadlock_timeout = '{timeout}'")

    def late():
        session(a_deadlock)
        assert x_claimed.wait(timeout=10)
        return payments.handle_callback(
            "fake", body=STATE.notification(ref, payment_id=str(a.pk)),
            headers={SIGNATURE_HEADER: SIGNATURE_OK}, source_ip="192.0.2.10")

    def x_creates():
        session(x_deadlock)
        return _create(payer="u-3", key="k-x", keys=("inv-1", "inv-2"))

    results, errors = _run_together([late, x_creates], timeout=30)
    a.refresh_from_db()
    return a, h, results, errors


@needs_postgres
@pytest.mark.django_db(transaction=True)
def test_a_late_success_never_dies_in_a_deadlock_with_a_create(settings, monkeypatch, caplog):
    """The reviewer's cycle with Postgres free to pick A (A has waited
    longest). A's INSERT waits at most the claim lock timeout, then leaves
    inv-1 to the creator: the callback answers, A is booked succeeded and
    flagged, and the paid reference still refuses the next payer."""
    assert connection.vendor == "postgresql"
    a, h, results, errors = _deadlock_stage(monkeypatch, settings,
                                            a_deadlock="1s", x_deadlock="10s")
    assert errors[0] is None, f"the late success died: {errors[0]!r}; A {a.status}"
    assert results[0][0] == 200, results
    assert (a.status, a.review_reason) == ("succeeded", "late_success"), a.status
    assert isinstance(errors[1], payments.PaymentError), (results, errors)
    assert errors[1].data["reason"] == "payment_in_progress"     # inv-2 is H's
    messages = [r.getMessage() for r in caplog.records]
    # lock_timeout (55P03) ended the wait, not Postgres' deadlock check (40P01)
    assert any("lock wait lost: LockNotAvailable" in m and str(a.pk) in m for m in messages), \
        ("the bounded wait left no trace", messages)
    assert not any("lost a lock wait" in m for m in messages), \
        "A died in the deadlock and was retried: the INSERT's wait was not bounded"
    assert _held_by(h, "inv-2")
    assert _refused(payer="u-4", key="k-d") == "paid"           # inv-1, claim or not


@needs_postgres
@pytest.mark.django_db(transaction=True)
def test_a_create_picked_as_the_deadlock_victim_is_refused_not_crashed(settings, monkeypatch):
    """The same cycle, with Postgres picking X: its claim step is tried once
    more, meets the cycle again, and answers 409 payment_in_progress — no
    500. A then claims inv-1 and is booked succeeded."""
    assert connection.vendor == "postgresql"
    a, h, results, errors = _deadlock_stage(monkeypatch, settings, a_deadlock="10s",
                                            x_deadlock="100ms", lock_timeout_ms=10000)
    assert errors[0] is None and results[0][0] == 200, (results, errors)
    assert isinstance(errors[1], payments.PaymentError), f"the create died: {errors[1]!r}"
    assert (errors[1].status, errors[1].data["reason"]) == (409, "payment_in_progress")
    assert a.status == "succeeded" and _held_by(a, "inv-1")
    assert _held_by(h, "inv-2")
    assert not Payment.objects.filter(payer_id="u-3").exists()


@needs_postgres
@pytest.mark.django_db(transaction=True)
def test_the_backfill_does_not_wait_on_a_create_in_progress(settings, monkeypatch):
    """An old open payment without a claim, and a create inserting the same
    reference's claim right now (not committed). The backfill's INSERT
    waits at most the claim lock timeout, reports the payment busy and goes
    on; a rerun after the create settles finds the reference contested."""
    assert connection.vendor == "postgresql"
    _settings(settings)
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    old, _ = _create(payer="u-0", key="k-0")
    _claims().all().delete()
    Payment.objects.filter(pk=old.pk).update(status="created")
    holding, release = threading.Event(), threading.Event()
    real = payments._insert_claim

    def staged(payment, ref_type, ref_key):
        out = real(payment, ref_type, ref_key)
        if payment.payer_id == "u-1":
            holding.set()
            release.wait(timeout=5)
        return out

    monkeypatch.setattr(payments, "_insert_claim", staged)

    def create():
        return _create(payer="u-1", key="k-a")

    def backfill():
        assert holding.wait(timeout=10)
        try:
            return _backfill()
        finally:
            release.set()

    results, errors = _run_together([create, backfill], timeout=30)
    assert errors == [None, None], errors
    assert f"busy: payment {old.pk}" in results[1] and "busy 1" in results[1], results[1]
    assert "contested 1" in _backfill()
