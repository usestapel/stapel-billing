"""HTTP surface of reference payments, through the real URLconf."""

from datetime import timedelta

import pytest
from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework.test import APIClient

from stapel_billing.models import Payment
from stapel_billing.tests import payment_host as host
from stapel_billing.tests.fake_provider import SIGNATURE_OK, STATE

BASE = "/billing/api/v1/payments"


@pytest.fixture
def setup(settings, db):
    host.reset()
    settings.STAPEL_BILLING = host.billing_settings(settings.STAPEL_BILLING)
    settings.STAPEL_POSTURE = host.PROTOTYPE
    return settings


@pytest.fixture
def fake():
    STATE.reset()
    return STATE


def _client(username, *, staff=False):
    user = get_user_model().objects.create_user(username=username, password="pw", is_staff=staff)
    client = APIClient()
    client.force_authenticate(user=user)
    return client, user


def _body(*keys, key="idem-1", **extra):
    return {
        "items": [{"reference_type": host.REFERENCE_TYPE, "reference_key": k} for k in keys],
        "method": "sbp",
        "idempotency_key": key,
        **extra,
    }


def test_create_then_repeat_returns_the_same_payment(setup):
    host.add_invoice("inv-1")
    client, _ = _client("payer")
    first = client.post(BASE, _body("inv-1"), format="json")
    assert first.status_code == 201, first.content
    data = first.json()
    assert data["status"] == "pending" and data["amount_minor"] == 450000
    assert data["confirmation"]["type"] == "redirect" and data["confirmation"]["url"]
    again = client.post(BASE, _body("inv-1"), format="json")
    assert again.status_code == 200 and again.json()["id"] == data["id"]


def test_client_amount_is_never_used_and_a_stale_total_is_refused(setup):
    host.add_invoice("inv-1", amount=450000)
    client, _ = _client("payer")
    resp = client.post(BASE, _body("inv-1", expected_amount_minor=1), format="json")
    assert resp.status_code == 409
    body = resp.json()
    assert body["localizable_error"] == "error.409.payment_amount_changed"
    assert body["params"]["amount_minor"] == 450000


def test_quote_and_options(setup):
    host.add_invoice("inv-1", amount=450000)
    host.add_invoice("inv-2", amount=295000)
    client, _ = _client("payer")
    q = client.post(f"{BASE}/quote", {"items": _body("inv-1", "inv-2")["items"]}, format="json")
    assert q.status_code == 200, q.content
    assert q.json()["amount_minor"] == 745000 and q.json()["available"] is True
    assert q.json()["recipient_name"] == "Recipient A"
    o = client.get(f"{BASE}/options", {"scope_key": "ws-nowhere"})
    assert o.json()["available"] is False and o.json()["reason"] == "not_configured"


def test_detail_is_private_to_the_payer(setup):
    host.add_invoice("inv-1")
    payer, _ = _client("payer")
    stranger, _ = _client("stranger")
    pid = payer.post(BASE, _body("inv-1"), format="json").json()["id"]
    assert payer.get(f"{BASE}/{pid}").status_code == 200
    assert stranger.get(f"{BASE}/{pid}").status_code == 404


def test_refresh_reads_the_provider(setup, fake):
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    client, _ = _client("payer")
    pid = client.post(BASE, _body("inv-1"), format="json").json()["id"]
    p = Payment.objects.get(pk=pid)
    fake.set_status(p.provider_ref, "succeeded")
    Payment.objects.filter(pk=pid).update(last_checked_at=timezone.now() - timedelta(minutes=5))
    assert client.get(f"{BASE}/{pid}").json()["status"] == "pending"
    assert client.get(f"{BASE}/{pid}", {"refresh": "true"}).json()["status"] == "succeeded"


def test_own_list_and_scope_list(setup):
    host.add_invoice("inv-1", facets={"unit": "12"})
    host.add_invoice("inv-2", amount=100000, facets={"unit": "14"})
    payer, user = _client("payer")
    payer.post(BASE, _body("inv-1", key="a"), format="json")
    payer.post(BASE, _body("inv-2", key="b"), format="json")
    own = payer.get(BASE).json()
    assert own["count"] == 2
    assert payer.get(f"{BASE}/scope", {"scope_key": host.SCOPE_A}).status_code == 403
    treasurer, _ = _client("treasurer", staff=True)
    listed = treasurer.get(f"{BASE}/scope", {"scope_key": host.SCOPE_A, "facet": "unit:14"}).json()
    assert listed["count"] == 1 and listed["results"][0]["amount_minor"] == 100000
    ordered = treasurer.get(f"{BASE}/scope", {"scope_key": host.SCOPE_A, "ordering": "amount_minor"}).json()
    assert [r["amount_minor"] for r in ordered["results"]] == [100000, 450000]
    by_amount = treasurer.get(f"{BASE}/scope", {"scope_key": host.SCOPE_A, "min_amount_minor": 200000}).json()
    assert by_amount["count"] == 1
    by_payer = treasurer.get(f"{BASE}/scope", {"scope_key": host.SCOPE_A, "payer_id": str(user.pk),
                                                "status": "pending,created"}).json()
    assert by_payer["count"] == 2


def test_refund_needs_the_capability(setup, fake):
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    payer, _ = _client("payer")
    pid = payer.post(BASE, _body("inv-1"), format="json").json()["id"]
    p = Payment.objects.get(pk=pid)
    fake.set_status(p.provider_ref, "succeeded")
    Payment.objects.filter(pk=pid).update(last_checked_at=None)
    assert payer.get(f"{BASE}/{pid}", {"refresh": "true"}).json()["status"] == "succeeded"
    assert payer.post(f"{BASE}/{pid}/refund", {"idempotency_key": "r1"}, format="json").status_code == 403
    staff, _ = _client("staff", staff=True)
    resp = staff.post(f"{BASE}/{pid}/refund", {"idempotency_key": "r1"}, format="json")
    assert resp.status_code == 200, resp.content
    assert resp.json()["status"] == "succeeded" and resp.json()["amount_minor"] == 450000


def test_callback_endpoint_dispatches_to_the_provider_check(setup, fake):
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    payer, _ = _client("payer")
    pid = payer.post(BASE, _body("inv-1"), format="json").json()["id"]
    ref = Payment.objects.get(pk=pid).provider_ref
    fake.set_status(ref, "succeeded")
    anon = APIClient()
    url = f"{BASE}/callbacks/fake"
    body = fake.notification(ref)
    denied = anon.post(url, body, content_type="application/json", HTTP_X_FAKE_SIGNATURE="forged")
    assert denied.status_code == 403
    ok = anon.post(url, body, content_type="application/json", HTTP_X_FAKE_SIGNATURE=SIGNATURE_OK)
    assert ok.status_code == 200
    assert Payment.objects.get(pk=pid).status == "succeeded"
    assert anon.post(f"{BASE}/callbacks/unknown", body, content_type="application/json",
                     HTTP_X_FAKE_SIGNATURE=SIGNATURE_OK).status_code == 404


def test_mock_page_and_driver(setup):
    host.add_invoice("inv-1")
    payer, _ = _client("payer")
    data = payer.post(BASE, _body("inv-1", return_url="acme://payments/done"), format="json").json()
    page_url = data["confirmation"]["url"]
    anon = APIClient()
    page = anon.get(page_url)
    assert page.status_code == 200 and b"late success" in page.content
    done = anon.post(page_url, {"outcome": "succeeded"})
    assert done.status_code == 302 and done["Location"] == "acme://payments/done"
    assert Payment.objects.get(pk=data["id"]).status == "succeeded"

    host.add_invoice("inv-2")
    other = payer.post(BASE, _body("inv-2", key="idem-2"), format="json").json()
    drive = payer.post(f"{BASE}/{other['id']}/mock", {"outcome": "failed"}, format="json")
    assert drive.status_code == 200 and drive.json()["payment"]["status"] == "failed"


def test_mock_surfaces_are_404_outside_the_prototype(setup, settings):
    host.add_invoice("inv-1")
    payer, _ = _client("payer")
    data = payer.post(BASE, _body("inv-1"), format="json").json()
    settings.STAPEL_POSTURE = host.LIVE
    assert APIClient().get(data["confirmation"]["url"]).status_code == 404
    assert payer.post(f"{BASE}/{data['id']}/mock", {"outcome": "succeeded"},
                      format="json").status_code == 404


def _lost_lock_waits(monkeypatch):
    """Every apply of the provider's answer loses its lock wait (Postgres
    picked it as a deadlock victim): billing answers PaymentBusy."""
    from django.db import OperationalError

    from stapel_billing import payments

    def lost(*args, **kwargs):
        exc = OperationalError("deadlock detected")
        exc.__cause__ = type("PgError", (Exception,), {"sqlstate": "40P01"})("deadlock detected")
        raise exc

    monkeypatch.setattr(payments, "_apply_snapshot_once", lost)


def test_the_mock_driver_answers_503_when_the_payment_is_busy(setup, monkeypatch):
    """Like a provider callback: nothing was written, ask again (no 500)."""
    host.add_invoice("inv-1")
    payer, _ = _client("payer")
    data = payer.post(BASE, _body("inv-1"), format="json").json()
    _lost_lock_waits(monkeypatch)
    drive = payer.post(f"{BASE}/{data['id']}/mock", {"outcome": "succeeded"}, format="json")
    assert drive.status_code == 503, drive.content
    assert drive.json()["outcome"] == "busy"
    assert drive.json()["payment"]["status"] == "pending"
    assert Payment.objects.get(pk=data["id"]).status == "pending"
    monkeypatch.undo()
    again = payer.post(f"{BASE}/{data['id']}/mock", {"outcome": "succeeded"}, format="json")
    assert again.status_code == 200 and again.json()["payment"]["status"] == "succeeded"


def test_the_mock_page_answers_503_when_the_payment_is_busy(setup, monkeypatch):
    host.add_invoice("inv-1")
    payer, _ = _client("payer")
    data = payer.post(BASE, _body("inv-1", return_url="acme://payments/done"), format="json").json()
    _lost_lock_waits(monkeypatch)
    page = APIClient().post(data["confirmation"]["url"], {"outcome": "succeeded"})
    assert page.status_code == 503, page.content
    assert Payment.objects.get(pk=data["id"]).status == "pending"


def test_guests_and_anonymous_are_refused(setup):
    assert APIClient().post(BASE, _body("inv-1"), format="json").status_code in (401, 403)
