"""``tasks.poll_payments`` while ``BILLING_REFERENCE_PAYMENTS`` is off.

Rows left open are still settled; with none the run costs one query.
"""
# ruff: noqa: F811 — the imported fixtures are used as argument names
import logging
from datetime import timedelta

import pytest
from django.utils import timezone

from stapel_billing import payments, tasks
from stapel_billing.conf import billing_settings
from stapel_billing.models import Payment, PaymentRefund
from stapel_billing.tests import payment_host as host
from stapel_billing.tests.test_reference_payments import (  # noqa: F401 — fixtures
    _create,
    _ref_events,
    events,
    fake,
    setup,
)


def _axis_off(settings, **extra):
    settings.STAPEL_BILLING = {
        **settings.STAPEL_BILLING, "BILLING_REFERENCE_PAYMENTS": False, **extra,
    }
    billing_settings.reload()


def _paid_with_the_callback_lost(fake):
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    payment, _ = _create(key="k-off")
    fake.set_status(payment.provider_ref, "succeeded")
    Payment.objects.filter(pk=payment.pk).update(
        next_check_at=timezone.now() - timedelta(seconds=1))
    return payment


def _row(**fields):
    values = dict(
        scope_key="s", payer_id="p", amount_minor=100, currency="USD",
        status="pending", provider="mock", method="card",
        idempotency_key=f"k-{Payment.objects.count()}", request_fingerprint="f",
    )
    values.update(fields)
    return Payment.objects.create(**values)


def _no_provider(monkeypatch):
    def asked(*args, **kwargs):
        raise AssertionError("a provider or a merchant was asked")

    monkeypatch.setattr(payments, "get_reference_provider", asked)
    monkeypatch.setattr(payments, "resolve_merchant", asked)


def test_a_paid_open_payment_is_settled(setup, fake, events):
    payment = _paid_with_the_callback_lost(fake)
    _axis_off(setup)

    report = tasks.poll_payments()

    payment.refresh_from_db()
    assert payment.status == "succeeded"
    assert report["changed"] == 1
    assert [n for n, _ in _ref_events(events)] == ["payment.completed"]


@pytest.mark.django_db
def test_nothing_open_costs_one_query(settings, monkeypatch, django_assert_num_queries):
    later = timezone.now() + timedelta(hours=1)
    # Nothing the poll would ever act on: final, and given up.
    _row(status="succeeded")
    given_up = _row(poll_gave_up_at=timezone.now())
    PaymentRefund.objects.create(payment=given_up, amount_minor=10, idempotency_key="r-1",
                                 poll_gave_up_at=later)
    _axis_off(settings)
    _no_provider(monkeypatch)

    with django_assert_num_queries(1):
        assert tasks.poll_payments() == {}


@pytest.mark.django_db
@pytest.mark.parametrize("fields", [
    {"next_check_at": timezone.now() + timedelta(hours=1)},
    {"status": "created"},
    {"provider_ref": "ref-1"},
    {"status": "expired", "status_reason": "provider_unconfirmed",
     "next_check_at": timezone.now()},
    {"status": "succeeded", "desk_changed_at": timezone.now(),
     "next_check_at": timezone.now()},
    {"status": "succeeded", "last_error": "desk_changed", "next_check_at": timezone.now()},
], ids=["scheduled", "intent", "stopped-without-record", "unconfirmed",
        "desk-evidence", "waiting-for-desk"])
def test_every_population_of_the_poll_counts_as_open(fields):
    assert not payments.has_unsettled_rows()
    _row(**fields)
    assert payments.has_unsettled_rows()
    assert payments.count_unsettled_rows() == (1, 0)


@pytest.mark.django_db
@pytest.mark.parametrize("last_error", ["", "poll_stopped"])
def test_a_pending_refund_alone_counts_as_open(last_error):
    paid = _row(status="succeeded")
    PaymentRefund.objects.create(payment=paid, amount_minor=10, idempotency_key="r-1",
                                 last_error=last_error)
    assert payments.has_unsettled_rows()
    assert payments.count_unsettled_rows() == (0, 1)


@pytest.mark.parametrize("unconfigured", [
    {"MERCHANTS": {}},
    {"MERCHANT_RESOLVER": "stapel_billing.tests.no_such_module.resolve"},
    {"MERCHANT_RESOLVER": None},
], ids=["no-merchants", "resolver-does-not-import", "resolver-none"])
def test_without_a_merchant_configuration_nothing_is_touched(
    setup, fake, monkeypatch, caplog, unconfigured
):
    payment = _paid_with_the_callback_lost(fake)
    _axis_off(setup, **unconfigured)
    _no_provider(monkeypatch)
    before = Payment.objects.filter(pk=payment.pk).values().get()

    with caplog.at_level(logging.WARNING, logger="stapel_billing"):
        assert tasks.poll_payments() == {}

    assert Payment.objects.filter(pk=payment.pk).values().get() == before
    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warnings) == 1 and warnings[0].levelno == logging.WARNING
    message = warnings[0].getMessage()
    assert "1 open payment(s) and 0 pending refund(s)" in message
    assert payment.payer_id not in message and str(payment.id) not in message


def test_a_raising_resolver_is_a_row_failure_not_a_task_failure(setup, fake, monkeypatch):
    payment = _paid_with_the_callback_lost(fake)
    _axis_off(setup)

    def broken(scope_key):
        raise RuntimeError("vault down")

    monkeypatch.setattr(payments, "resolve_merchant", broken)

    report = tasks.poll_payments()

    payment.refresh_from_db()
    assert payment.status == "pending" and report["errors"] == 1
