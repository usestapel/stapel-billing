"""YooKassaProvider in isolation: mapping, callback transport check, errors.

Fixtures follow the provider's published OpenAPI reference: 36-character
payment ids, decimal-string amounts, ``recipient.account_id`` as a numeric
string, the documented ``cancellation_details.reason`` vocabulary.
"""

import json

import pytest

from stapel_billing.merchants import Merchant
from stapel_billing.providers.base import (
    ProviderNotConfiguredError,
    ProviderPaymentRequest,
    ProviderRejected,
    ProviderUnavailable,
)
from stapel_billing.providers.yookassa import YooKassaProvider, map_status
from stapel_billing.tests.yookassa_fake import FakeResponse

MERCHANT = Merchant(provider="yookassa", account_id="100500",
                    secret="test_Fh8hUAVVBGUGbjmlzba6TB0iyUbos_lueTHE-axOwM0")

PAYMENT = {
    "id": "22d6d597-000f-5000-9000-145f6df21d6f",
    "status": "succeeded",
    "paid": True,
    "amount": {"value": "7450.00", "currency": "RUB"},
    "income_amount": {"value": "7376.25", "currency": "RUB"},
    "captured_at": "2026-12-01T10:03:00.000Z",
    "created_at": "2026-12-01T10:00:00.000Z",
    "description": "Invoice 1042",
    "metadata": {"payment_id": "0b7c1c3e-5d2a-4f8e-9a71-2c4d5e6f7a80"},
    "payment_method": {"type": "sbp", "id": "22d6d597-000f-5000-9000-145f6df21d6f", "saved": False,
                       "sbp_operation_id": "1027088AE4CB48CB81287833347A8777"},
    "recipient": {"account_id": "100500", "gateway_id": "2012345"},
    "refundable": True,
    "refunded_amount": {"value": "0.00", "currency": "RUB"},
    "test": False,
}


class _Session:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def __call__(self):
        return self

    def request(self, method, url, **kw):
        self.calls.append((method, url, kw))
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


@pytest.fixture
def provider(monkeypatch, settings):
    return YooKassaProvider()


def _with(monkeypatch, response):
    session = _Session(response)
    monkeypatch.setattr(YooKassaProvider, "session_factory", session)
    return session


@pytest.mark.parametrize("status,reason,expected", [
    ("pending", "", "pending"),
    ("waiting_for_capture", "", "pending"),
    ("succeeded", "", "succeeded"),
    ("canceled", "expired_on_confirmation", "expired"),
    ("canceled", "expired_on_capture", "expired"),
    ("canceled", "canceled_by_merchant", "cancelled"),
    ("canceled", "insufficient_funds", "failed"),
    ("canceled", "3d_secure_failed", "failed"),
    ("something_new", "", "pending"),
])
def test_status_mapping(status, reason, expected):
    assert map_status(status, reason) == expected


def test_fetch_parses_the_documented_object(provider, monkeypatch, db):
    _with(monkeypatch, FakeResponse(200, PAYMENT))
    snap = provider.fetch_payment(merchant=MERCHANT, provider_ref=PAYMENT["id"])
    assert snap.status == "succeeded" and snap.amount_minor == 745000
    assert snap.account_id == "100500" and snap.payment_id == PAYMENT["metadata"]["payment_id"]
    assert snap.refunded_minor == 0 and not snap.awaiting_capture


def test_qr_confirmation_is_returned_as_a_payload(provider, monkeypatch, db):
    body = dict(PAYMENT, status="pending", paid=False,
                confirmation={"type": "qr", "confirmation_data": "https://qr.nspk.ru/AS1A0003TEST"})
    session = _with(monkeypatch, FakeResponse(200, body))
    request = ProviderPaymentRequest(
        payment_id="0b7c1c3e-5d2a-4f8e-9a71-2c4d5e6f7a80", idempotence_key="0b7c1c3e-5d2a-4f8e-9a71-2c4d5e6f7a80",
        amount_minor=745000, currency="RUB", method="card", description="Invoice 1042",
        return_url="https://app.example.com/payments", confirmation="qr",
    )
    snap = provider.create_payment(merchant=MERCHANT, request=request)
    assert snap.confirmation == {"type": "qr", "qr_payload": "https://qr.nspk.ru/AS1A0003TEST"}
    sent = session.calls[0][2]["json"]
    assert sent["confirmation"] == {"type": "qr", "return_url": "https://app.example.com/payments"}
    assert sent["payment_method_data"] == {"type": "bank_card"}


@pytest.mark.parametrize("response,error", [
    (ConnectionError("reset"), ProviderUnavailable),
    (FakeResponse(500, {"type": "error", "code": "internal_server_error"}), ProviderUnavailable),
    (FakeResponse(429, {"type": "error", "code": "too_many_requests"}), ProviderUnavailable),
    (FakeResponse(401, {"type": "error", "code": "invalid_credentials"}), ProviderUnavailable),
    (FakeResponse(400, {"type": "error", "code": "invalid_request", "description": "x"}), ProviderRejected),
    (FakeResponse(200, {"id": "short"}), ProviderUnavailable),
])
def test_error_classes(provider, monkeypatch, response, error, db):
    _with(monkeypatch, response)
    with pytest.raises(error):
        provider.fetch_payment(merchant=MERCHANT, provider_ref=PAYMENT["id"]) if error is not ProviderRejected \
            else provider.create_payment(merchant=MERCHANT, request=ProviderPaymentRequest(
                payment_id="p", idempotence_key="p", amount_minor=1, currency="RUB", method="sbp",
                description="d", return_url="https://app.example.com"))


def test_no_credentials_no_call(provider, monkeypatch):
    session = _with(monkeypatch, FakeResponse(200, PAYMENT))
    with pytest.raises(ProviderNotConfiguredError):
        provider.fetch_payment(merchant=Merchant(provider="yookassa", account_id="100500"),
                               provider_ref=PAYMENT["id"])
    assert session.calls == []


def _note(event="payment.succeeded", obj=None):
    return json.dumps({"type": "notification", "event": event, "object": obj or PAYMENT}).encode()


@pytest.mark.parametrize("ip,accepted", [
    ("185.71.76.1", True),
    ("185.71.77.31", True),
    ("77.75.153.100", True),
    ("77.75.156.11", True),
    ("77.75.156.35", True),
    ("77.75.154.200", True),
    ("2a02:5180::1", True),
    ("77.75.156.12", False),
    ("185.71.76.32", False),
    ("10.0.0.1", False),
    ("", False),
    (None, False),
])
def test_callback_source_allowlist(provider, ip, accepted):
    verdict = provider.verify_callback(body=_note(), headers={}, source_ip=ip)
    assert verdict.accepted is accepted
    if accepted:
        assert verdict.provider_ref == PAYMENT["id"]
        assert verdict.payment_id == PAYMENT["metadata"]["payment_id"]


@pytest.mark.parametrize("body,reason", [
    (b"not json", "body_unreadable"),
    (json.dumps({"type": "other", "event": "payment.succeeded", "object": {}}).encode(), "not_a_notification"),
    (_note(obj={"id": "123"}), "object_id_invalid"),
])
def test_malformed_callbacks(provider, body, reason):
    verdict = provider.verify_callback(body=body, headers={}, source_ip="185.71.76.1")
    assert not verdict.accepted and verdict.reason == reason


def test_refund_callback_points_at_the_payment(provider):
    refund = {"id": "2ddd77af-0bd7-500d-895b-c475c55fdefc", "payment_id": PAYMENT["id"],
              "status": "succeeded", "amount": {"value": "100.00", "currency": "RUB"},
              "created_at": "2026-12-01T11:00:00.000Z"}
    verdict = provider.verify_callback(body=_note("refund.succeeded", refund), headers={},
                                       source_ip="185.71.76.1")
    assert verdict.accepted and verdict.provider_ref == PAYMENT["id"]


def test_stripe_surface_is_refused():
    with pytest.raises(ProviderNotConfiguredError):
        YooKassaProvider().create_checkout_session(user=None, package="x", plan=None,
                                                   success_url="", cancel_url="")
