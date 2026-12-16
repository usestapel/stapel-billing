"""Reference payments: the paths to ``succeeded`` and the windows around them.

Runs on the provider-neutral fake (``fake_provider.py``). The concurrency
tests need a real server (``STAPEL_TEST_DATABASE_URL``): SQLite serialises
writers and ignores ``SELECT ... FOR UPDATE``, so it cannot show a race.
"""

import os
import threading
from datetime import timedelta

import pytest
from django.db import connection, connections
from django.utils import timezone

from stapel_billing import payments
from stapel_billing.models import (
    Payment,
    PaymentReferenceClaim,
    PaymentRefund,
    PaymentStatusChange,
)
from stapel_billing.tests import payment_host as host
from stapel_billing.tests.fake_provider import SIGNATURE_HEADER, SIGNATURE_OK, STATE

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


def _ref_events(name=None):
    return [(n, p) for n, p in list(_SEEN) if p.get("payment_id") and (name is None or n == name)]


def _settings(settings):
    host.reset()
    STATE.reset()
    settings.STAPEL_BILLING = {
        **host.billing_settings(settings.STAPEL_BILLING, provider_b="fake"),
        "REFERENCE_PROVIDERS": {"fake": "stapel_billing.tests.fake_provider.FakeProvider"},
    }
    settings.STAPEL_POSTURE = host.LIVE
    _subscribe()
    _SEEN.clear()


@pytest.fixture
def setup(settings, db):
    _settings(settings)
    return settings


def _create(payer="u-1", keys=("inv-1",), key="k-1", **kw):
    return payments.create_payment(
        payer_id=payer,
        items=[{"reference_type": host.REFERENCE_TYPE, "reference_key": k} for k in keys],
        method="sbp", idempotency_key=key, **kw,
    )


def _callback(body):
    return payments.handle_callback("fake", body=body, headers={SIGNATURE_HEADER: SIGNATURE_OK},
                                    source_ip="192.0.2.10")


# ─── Which provider object a payment may adopt ───────────────────────


def test_a_foreign_object_without_our_id_is_never_adopted(setup):
    """The create's answer was lost; a callback names some OTHER object.

    The object is visible with the merchant's credentials and has the same
    amount, but its metadata does not name this payment (a payment made at
    the same account by something else). Adopting it would settle our
    payment with somebody else's money.
    """
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    STATE.fail_next = ["lost"]
    with pytest.raises(payments.PaymentError):
        _create(key="k-lost")
    p = Payment.objects.get()
    assert p.status == "created" and not p.provider_ref
    foreign = STATE.add_object(account_id=host.SHOP_B, amount_minor=450000, status="succeeded")
    status, outcome = _callback(STATE.notification(foreign, payment_id=str(p.id)))
    p.refresh_from_db()
    assert p.provider_ref != foreign
    assert p.status == "created"
    assert not _ref_events("payment.completed")
    assert outcome == "rejected"


def test_our_own_object_is_adopted_from_a_callback_before_the_create_answer(setup):
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    STATE.fail_next = ["lost"]
    with pytest.raises(payments.PaymentError):
        _create(key="k-lost")
    p = Payment.objects.get()
    (ref,) = STATE.objects
    STATE.set_status(ref, "succeeded")
    assert _callback(STATE.notification(ref, payment_id=str(p.id))) == (200, "applied")
    p.refresh_from_db()
    assert (p.provider_ref, p.status) == (ref, "succeeded")
    assert len(_ref_events("payment.completed")) == 1


def test_one_provider_object_never_settles_two_payments(setup):
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    host.add_invoice("inv-2", scope=host.SCOPE_B)
    first, _ = _create(keys=("inv-1",), key="k-a")
    second, _ = _create(keys=("inv-2",), key="k-b")
    STATE.set_status(first.provider_ref, "succeeded")
    from stapel_billing.providers.base import ProviderPayment

    replay = ProviderPayment(provider_ref=first.provider_ref, status="succeeded",
                             provider_status="succeeded", amount_minor=450000, currency="RUB",
                             account_id=host.SHOP_B, payment_id="")
    assert payments.apply_snapshot(second.id, replay, source="callback") == "rejected"
    second.refresh_from_db()
    assert second.status == "pending" and second.provider_ref != first.provider_ref


# ─── Flags are measured ──────────────────────────────────────────────


def test_a_test_mode_object_is_announced_as_test(setup):
    """The merchant is configured live; the provider says the money is test money."""
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    STATE.test = True
    p, _ = _create()
    STATE.set_status(p.provider_ref, "succeeded")
    _callback(STATE.notification(p.provider_ref))
    p.refresh_from_db()
    assert p.status == "succeeded"
    assert p.test is True
    (_, payload), = _ref_events("payment.completed")
    assert payload["test"] is True


# ─── Provider idempotence windows ────────────────────────────────────


def test_a_client_retry_after_the_key_window_does_not_create_a_second_object(setup):
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    STATE.fail_next = ["lost"]
    with pytest.raises(payments.PaymentError):
        _create(key="k-lost")
    Payment.objects.update(created_at=timezone.now() - timedelta(hours=25))
    STATE.forget_keys()
    again, created = _create(key="k-lost")
    assert not created
    assert len(STATE.objects) == 1
    # Not re-sent: past the bound the replay expires the intent.
    assert (again.status, again.status_reason) == ("expired", "provider_unconfirmed")
    assert not again.provider_ref


def test_a_refund_is_not_resent_after_the_key_window(setup):
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    p, _ = _create()
    STATE.set_status(p.provider_ref, "succeeded")
    _callback(STATE.notification(p.provider_ref))
    STATE.fail_next = ["lost"]
    with pytest.raises(payments.PaymentError):
        payments.refund_payment(p.id, idempotency_key="r-1", amount_minor=100000)
    assert len(STATE.refunds) == 1
    PaymentRefund.objects.update(created_at=timezone.now() - timedelta(hours=25))
    STATE.forget_keys()
    with pytest.raises(payments.PaymentError) as exc:
        payments.refund_payment(p.id, idempotency_key="r-1", amount_minor=100000)
    assert exc.value.status == 502
    assert len(STATE.refunds) == 1


def test_a_pending_refund_inside_the_window_is_resent_with_its_key(setup):
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    p, _ = _create()
    STATE.set_status(p.provider_ref, "succeeded")
    _callback(STATE.notification(p.provider_ref))
    STATE.refund_status = "pending"
    first = payments.refund_payment(p.id, idempotency_key="r-1", amount_minor=100000)
    assert first.status == "pending"
    again = payments.refund_payment(p.id, idempotency_key="r-1", amount_minor=100000)
    assert again.pk == first.pk and len(STATE.refunds) == 1


# ─── Concurrency (PostgreSQL) ─────────────────────────────────────────

needs_postgres = pytest.mark.skipif(
    not os.environ.get("STAPEL_TEST_DATABASE_URL"),
    reason="needs a real Postgres: set STAPEL_TEST_DATABASE_URL",
)


def _run_together(fns, timeout=20):
    """Start every fn at once, each on its own connection; return results/errors."""
    barrier = threading.Barrier(len(fns))
    results, errors = [None] * len(fns), []

    def runner(i, fn):
        try:
            barrier.wait(timeout=timeout)
            results[i] = fn()
        except Exception as exc:  # noqa: BLE001 — reported by the caller
            errors.append(exc)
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
def test_callback_poll_and_refresh_racing_emit_completed_exactly_once(settings):
    assert connection.vendor == "postgresql"
    _settings(settings)
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    p, _ = _create()
    STATE.set_status(p.provider_ref, "succeeded")
    Payment.objects.filter(pk=p.pk).update(next_check_at=timezone.now() - timedelta(seconds=1))
    body = STATE.notification(p.provider_ref)
    fns = [
        lambda: _callback(body),
        lambda: _callback(body),
        lambda: payments.refresh_payment(Payment.objects.get(pk=p.pk)),
        lambda: payments.refresh_payment(Payment.objects.get(pk=p.pk)),
        lambda: payments.poll_payments(),
    ]
    _, errors = _run_together(fns)
    assert not errors, errors
    p.refresh_from_db()
    assert p.status == "succeeded"
    completed = [pl for _, pl in _ref_events("payment.completed") if pl["payment_id"] == str(p.id)]
    assert len(completed) == 1
    assert PaymentStatusChange.objects.filter(payment=p, to_status="succeeded", applied=True).count() == 1


@needs_postgres
@pytest.mark.django_db(transaction=True)
def test_two_payments_for_one_reference_succeeding_together_raise_review(settings, monkeypatch):
    """Both check "is this reference already paid?" before either commits."""
    assert connection.vendor == "postgresql"
    _settings(settings)
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    a, _ = _create(payer="u-1", key="k-a")
    # Two open payments for one reference exist only when an older release
    # (no reference claim) wrote one of them: the review is the backstop.
    PaymentReferenceClaim.objects.filter(payment=a).delete()
    b, _ = _create(payer="u-2", key="k-b")
    STATE.set_status(a.provider_ref, "succeeded")
    STATE.set_status(b.provider_ref, "succeeded")

    real = payments._repeat_reference
    gate = threading.Barrier(2)

    def staged(payment):
        answer = real(payment)
        try:
            gate.wait(timeout=3)  # both have looked before either commits
        except threading.BrokenBarrierError:
            pass  # the other one is (correctly) waiting for our lock
        return answer

    monkeypatch.setattr(payments, "_repeat_reference", staged)
    _, errors = _run_together([
        lambda: _callback(STATE.notification(a.provider_ref)),
        lambda: _callback(STATE.notification(b.provider_ref)),
    ])
    assert not errors, errors
    completed = _ref_events("payment.completed")
    review = _ref_events("payment.needs_review")
    assert len(completed) == 1, completed
    assert len(review) == 1 and review[0][1]["review_reason"] == "repeat_reference_payment"


# ─── The seam other modules read ─────────────────────────────────────


def test_only_a_single_item_payment_carries_the_top_level_reference(setup):
    """Order/reservation consumers act on the top-level ``reference_type`` only.

    It is the declared type of the payment's ONLY item, priced by that type's
    quote — never another type's, never one of several items.
    """
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    host.add_invoice("inv-2", scope=host.SCOPE_B)
    host.add_invoice("inv-3", scope=host.SCOPE_B)
    single, _ = _create(keys=("inv-1",), key="k-1")
    double, _ = _create(keys=("inv-2", "inv-3"), key="k-2")
    for p in (single, double):
        STATE.set_status(p.provider_ref, "succeeded")
        _callback(STATE.notification(p.provider_ref))
    by_id = {pl["payment_id"]: pl for _, pl in _ref_events()}
    one, two = by_id[str(single.id)], by_id[str(double.id)]
    assert (one["reference_type"], one["reference_key"]) == (host.REFERENCE_TYPE, "inv-1")
    assert one["amount"] == "4500.00" and one["currency"] == "RUB"
    assert "reference_type" not in two and "reference_key" not in two
    assert [i["reference_key"] for i in two["items"]] == ["inv-2", "inv-3"]
