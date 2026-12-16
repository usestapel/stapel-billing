"""A merchant resolver that raises, met on a caller's path.

The caller gets the documented "unavailable" answer — never an unhandled
error — nothing changes, and one log line names the scope. The poll and the
provider callbacks already treat a raise as transient (their own tests).
"""

import logging

import pytest
from django.contrib.auth import get_user_model
from rest_framework.test import APIClient

from stapel_billing import payments
from stapel_billing.models import Payment, PaymentRefund
from stapel_billing.providers.base import ProviderUnavailable
from stapel_billing.tests import payment_host as host
from stapel_billing.tests.fake_provider import STATE

BASE = "/billing/api/v1/payments"


class ResolverDown(RuntimeError):
    pass


def _boom(scope_key):
    raise ResolverDown("resolver backend down")


@pytest.fixture
def setup(settings, db):
    host.reset()
    STATE.reset()
    settings.STAPEL_BILLING = host.billing_settings(settings.STAPEL_BILLING)
    settings.STAPEL_POSTURE = host.PROTOTYPE
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    return settings


def _down(settings):
    settings.STAPEL_BILLING = {**settings.STAPEL_BILLING, "MERCHANT_RESOLVER": _boom}


def _items(ref="inv-1"):
    return [{"reference_type": host.REFERENCE_TYPE, "reference_key": ref}]


def _create(key="k-1", ref="inv-1"):
    if ref not in host.INVOICES:
        host.add_invoice(ref, scope=host.SCOPE_B)
    return payments.create_payment(payer_id="u-1", items=_items(ref), method="sbp",
                                   idempotency_key=key)


def _client(username, *, staff=False):
    user = get_user_model().objects.create_user(username=username, password="pw", is_staff=staff)
    client = APIClient()
    client.force_authenticate(user=user)
    return client, user


def _resolver_lines(caplog):
    return [r for r in caplog.records if "merchant resolver failed" in r.getMessage()]


def _paid():
    p, _ = _create()
    STATE.set_status(p.provider_ref, "succeeded")
    payments.refresh_payment(p)
    return Payment.objects.get(pk=p.pk)


def test_quote_answers_unavailable(setup, caplog):
    _down(setup)
    with pytest.raises(payments.PaymentError) as exc:
        payments.quote_items(_items(), payer_id="u-1")
    assert (exc.value.status, exc.value.key) == (503, "error.503.quote_unavailable")
    assert len(_resolver_lines(caplog)) == 1
    assert host.SCOPE_B in _resolver_lines(caplog)[0].getMessage()


def test_create_answers_unavailable_and_writes_nothing(setup):
    _down(setup)
    with pytest.raises(payments.PaymentError) as exc:
        _create()
    assert exc.value.status == 503
    assert not Payment.objects.exists()


def test_a_replay_of_an_intent_answers_unavailable_and_changes_nothing(setup):
    STATE.fail_next = ["transport"]
    with pytest.raises(payments.PaymentError):
        _create()
    before = Payment.objects.values().get()
    _down(setup)
    with pytest.raises(payments.PaymentError) as exc:
        _create()
    assert (exc.value.status, exc.value.key) == (502, "error.502.payment_provider_unavailable")
    assert Payment.objects.values().get() == before


def test_refresh_payment_raises_provider_unavailable(setup, caplog):
    p, _ = _create()
    _down(setup)
    with pytest.raises(ProviderUnavailable):
        payments.refresh_payment(p)
    assert len(_resolver_lines(caplog)) == 1


def test_refresh_refund_raises_provider_unavailable(setup):
    p = _paid()
    STATE.refund_status = "pending"
    refund = payments.refund_payment(p.pk, idempotency_key="r-1", amount_minor=1000)
    _down(setup)
    with pytest.raises(ProviderUnavailable):
        payments.refresh_refund(refund)
    assert PaymentRefund.objects.get().status == "pending"


def test_refund_answers_unavailable_and_writes_nothing(setup):
    p = _paid()
    _down(setup)
    with pytest.raises(payments.PaymentError) as exc:
        payments.refund_payment(p.pk, idempotency_key="r-1", amount_minor=1000)
    assert (exc.value.status, exc.value.key) == (502, "error.502.payment_provider_unavailable")
    assert not PaymentRefund.objects.exists()


def test_a_refund_replay_answers_unavailable_at_its_second_check(setup):
    p = _paid()
    STATE.fail_next = ["transport"]
    with pytest.raises(payments.PaymentError):
        payments.refund_payment(p.pk, idempotency_key="r-1", amount_minor=1000)
    _down(setup)
    with pytest.raises(payments.PaymentError) as exc:
        payments.refund_payment(p.pk, idempotency_key="r-1", amount_minor=1000)
    assert exc.value.status == 502
    assert PaymentRefund.objects.get().status == "pending"


def test_the_views_answer_unavailable_not_500(setup, caplog):
    client, user = _client("payer")
    body = {"items": _items(), "method": "sbp", "idempotency_key": "idem-1"}
    _down(setup)
    caplog.set_level(logging.ERROR)
    quote = client.post(f"{BASE}/quote", {"items": _items()}, format="json")
    assert quote.status_code == 503
    created = client.post(BASE, body, format="json")
    assert created.status_code == 503
    assert created.json()["localizable_error"] == "error.503.quote_unavailable"


def test_the_payment_views_after_creation_answer_unavailable_not_500(setup):
    client, user = _client("payer", staff=True)
    STATE.fail_next = ["transport"]
    body = {"items": _items(), "method": "sbp", "idempotency_key": "idem-1"}
    assert client.post(BASE, body, format="json").status_code == 502
    payment = Payment.objects.get()
    healthy = dict(setup.STAPEL_BILLING)
    _down(setup)
    replay = client.post(BASE, body, format="json")
    assert replay.status_code == 502
    detail = client.get(f"{BASE}/{payment.pk}", {"refresh": "true"})
    assert detail.status_code == 200 and detail.json()["status"] == "created"
    setup.STAPEL_BILLING = healthy
    payments.refresh_payment(Payment.objects.get())
    STATE.set_status(Payment.objects.get().provider_ref, "succeeded")
    payments.refresh_payment(Payment.objects.get())
    _down(setup)
    refund = client.post(f"{BASE}/{payment.pk}/refund", {"idempotency_key": "r-1"},
                         format="json")
    assert refund.status_code == 502
    options = client.get(f"{BASE}/options", {"scope_key": host.SCOPE_B})
    assert options.status_code == 200 and options.json()["available"] is False
    assert options.json()["reason"] == "resolver_unavailable"


def test_the_poll_meets_a_raising_resolver_as_before(setup, caplog):
    p = _paid()
    STATE.refund_status = "pending"
    payments.refund_payment(p.pk, idempotency_key="r-1", amount_minor=1000)
    _create(key="k-2", ref="inv-2")
    Payment.objects.update(next_check_at=None)
    Payment.objects.filter(status="pending").update(next_check_at="2000-01-01T00:00:00Z")
    PaymentRefund.objects.update(updated_at="2000-01-01T00:00:00Z")
    _down(setup)
    report = payments.poll_payments()
    assert report["errors"] == 2 and report["unavailable"] == 0
    assert not _resolver_lines(caplog)
