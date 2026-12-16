"""Reference payments: quotes, the state machine, callbacks, polling, refunds.

The provider side is either the MockProvider (prototype posture) or the
provider-neutral fake (``fake_provider.py``). Concrete provider adapters are
separate distributions and test their own wire format.
"""

import logging
from datetime import timedelta

import pytest
from django.utils import timezone

from stapel_billing import payments
from stapel_billing.merchants import Merchant, resolve_merchant
from stapel_billing.models import (
    MockProviderObject,
    Payment,
    PaymentItem,
    PaymentProviderEvent,
    PaymentStatusChange,
)
from stapel_billing.providers.base import ProviderPayment
from stapel_billing.tests import payment_host as host
from stapel_billing.tests.fake_provider import SIGNATURE_HEADER, SIGNATURE_OK, STATE

CALLBACK_IP = "192.0.2.10"
FAKE = {"fake": "stapel_billing.tests.fake_provider.FakeProvider"}


def _with_fake(conf):
    return {**conf, "REFERENCE_PROVIDERS": FAKE}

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


@pytest.fixture
def events():
    _subscribe()
    _SEEN.clear()
    return _SEEN


def _ref_events(seen):
    return [(n, p) for n, p in seen if p.get("payment_id")]


@pytest.fixture
def setup(settings, db):
    host.reset()
    settings.STAPEL_BILLING = _with_fake(host.billing_settings(settings.STAPEL_BILLING))
    settings.STAPEL_POSTURE = host.PROTOTYPE
    return settings


@pytest.fixture
def fake():
    STATE.reset()
    return STATE


def _create(payer="u-1", keys=("inv-1",), method="sbp", key="k-1", **kw):
    return payments.create_payment(
        payer_id=payer,
        items=[{"reference_type": host.REFERENCE_TYPE, "reference_key": k} for k in keys],
        method=method,
        idempotency_key=key,
        **kw,
    )


def _callback(fake, pid, payment_id=None, signature=SIGNATURE_OK):
    return payments.handle_callback(
        "fake", body=fake.notification(pid, payment_id=payment_id),
        headers={SIGNATURE_HEADER: signature}, source_ip=CALLBACK_IP,
    )


# ─── Money arithmetic ─────────────────────────────────────────────────


class TestMoney:
    def test_decimal_round_trip_is_exact(self):
        assert payments.minor_to_decimal(745000, "RUB") == "7450.00"
        assert payments.decimal_to_minor("7450.00", "RUB") == 745000
        assert payments.decimal_to_minor("0.10", "RUB") == 10
        assert payments.minor_to_decimal(500, "JPY") == "500"

    def test_more_precision_than_the_currency_is_unmeasurable(self):
        assert payments.decimal_to_minor("1.005", "RUB") is None
        assert payments.decimal_to_minor("abc", "RUB") is None


# ─── The state machine matrix ─────────────────────────────────────────


def _row(status, amount=450000):
    p = Payment.objects.create(
        payer_id="u-1", scope_key=host.SCOPE_A, provider="mock", merchant_account_id=host.SHOP_A,
        provider_ref="9c0f1d2e-000f-5000-8000-0a1b2c3d4e5f", method="sbp", currency="RUB",
        amount_minor=amount, status=status, idempotency_key=f"m-{status}-{amount}",
        request_fingerprint="x",
    )
    PaymentItem.objects.create(payment=p, reference_type=host.REFERENCE_TYPE,
                               reference_key="inv-9", amount_minor=amount)
    return p


def _snap(status, amount=450000, currency="RUB", account=host.SHOP_A, **kw):
    return ProviderPayment(
        provider_ref="9c0f1d2e-000f-5000-8000-0a1b2c3d4e5f", status=status,
        provider_status=status, amount_minor=amount, currency=currency, account_id=account, **kw,
    )


MATRIX = [
    # current, reported, resulting status, outcome, events, needs_review
    ("created", "pending", "pending", "applied", [], False),
    ("created", "succeeded", "succeeded", "applied", ["payment.completed"], False),
    ("created", "failed", "failed", "applied", ["payment.failed"], False),
    ("pending", "pending", "pending", "duplicate", [], False),
    ("pending", "succeeded", "succeeded", "applied", ["payment.completed"], False),
    ("pending", "failed", "failed", "applied", ["payment.failed"], False),
    ("pending", "cancelled", "cancelled", "applied", ["payment.failed"], False),
    ("pending", "expired", "expired", "applied", ["payment.failed"], False),
    ("succeeded", "succeeded", "succeeded", "duplicate", [], False),
    ("succeeded", "pending", "succeeded", "stale", [], False),
    ("succeeded", "cancelled", "succeeded", "review", ["payment.needs_review"], True),
    ("succeeded", "failed", "succeeded", "review", ["payment.needs_review"], True),
    ("expired", "succeeded", "succeeded", "review", ["payment.needs_review"], True),
    ("cancelled", "succeeded", "succeeded", "review", ["payment.needs_review"], True),
    ("failed", "succeeded", "succeeded", "review", ["payment.needs_review"], True),
    ("expired", "pending", "expired", "stale", [], False),
    ("failed", "cancelled", "failed", "conflict", [], False),
    ("expired", "expired", "expired", "duplicate", [], False),
]


@pytest.mark.parametrize("current,reported,status,outcome,emitted,review", MATRIX)
def test_state_machine(setup, events, current, reported, status, outcome, emitted, review):
    p = _row(current)
    assert payments.apply_snapshot(p.id, _snap(reported), source="poll") == outcome
    p.refresh_from_db()
    assert p.status == status
    assert p.needs_review is review
    assert [n for n, _ in _ref_events(events)] == emitted
    # Every reported status leaves a trace, applied or not (except a plain duplicate).
    if outcome != "duplicate":
        assert PaymentStatusChange.objects.filter(payment=p, to_status=reported).exists()


def test_the_matrix_covers_every_allowed_transition():
    covered = {(c, r) for c, r, *_ in MATRIX}
    allowed = {(c, t) for c, ts in payments.ALLOWED_TRANSITIONS.items() for t in ts}
    # created -> cancelled/expired run the same branch as pending -> cancelled/expired.
    assert allowed - covered <= {("created", "cancelled"), ("created", "expired")}


@pytest.mark.parametrize("snap_kwargs,reason", [
    ({"amount": 449900}, "amount_mismatch"),
    ({"amount": None}, "amount_mismatch"),
    ({"currency": "USD"}, "currency_mismatch"),
    ({"account": host.SHOP_B}, "recipient_mismatch"),
])
def test_a_success_for_something_else_is_review_not_completion(setup, events, snap_kwargs, reason):
    p = _row("pending")
    assert payments.apply_snapshot(p.id, _snap("succeeded", **snap_kwargs), source="poll") == "review"
    p.refresh_from_db()
    assert (p.status, p.needs_review, p.review_reason) == ("succeeded", True, reason)
    names = [n for n, _ in _ref_events(events)]
    assert names == ["payment.needs_review"]
    payload = _ref_events(events)[0][1]
    assert payload["review_reason"] == reason
    assert payload["items"][0]["reference_key"] == "inv-9"


def test_the_review_fact_is_emitted_once_however_often_it_is_repeated(setup, events):
    p = _row("expired")
    for _ in range(3):
        payments.apply_snapshot(p.id, _snap("succeeded"), source="callback")
    assert [n for n, _ in _ref_events(events)] == ["payment.needs_review"]


def test_a_second_paid_payment_for_one_reference_goes_to_review(setup, events):
    first = _row("succeeded")
    second = Payment.objects.create(
        payer_id="u-2", scope_key=host.SCOPE_A, provider="mock", merchant_account_id=host.SHOP_A,
        provider_ref="9c0f1d2e-000f-5000-8000-0a1b2c3d4e60", method="sbp", currency="RUB",
        amount_minor=450000, status="pending", idempotency_key="k-other", request_fingerprint="x",
    )
    PaymentItem.objects.create(payment=second, reference_type=host.REFERENCE_TYPE,
                               reference_key="inv-9", amount_minor=450000)
    snap = ProviderPayment(provider_ref=second.provider_ref, status="succeeded", provider_status="succeeded",
                           amount_minor=450000, currency="RUB", account_id=host.SHOP_A)
    assert payments.apply_snapshot(second.id, snap, source="callback") == "review"
    second.refresh_from_db()
    assert second.review_reason == "repeat_reference_payment"
    assert first.pk != second.pk


# ─── Create: quotes, idempotency, availability ───────────────────────


class TestCreate:
    def test_amount_comes_from_the_quote_and_items_are_kept(self, setup, events):
        host.add_invoice("inv-1", amount=450000)
        host.add_invoice("inv-2", amount=295000)
        payment, created = _create(keys=("inv-1", "inv-2"))
        assert created and payment.amount_minor == 745000
        assert payment.status == "pending" and payment.provider_ref
        assert [(i.reference_key, i.amount_minor) for i in payment.items.all()] == [
            ("inv-1", 450000), ("inv-2", 295000)]
        assert payment.confirmation["url"].endswith(payment.provider_ref)

    def test_same_key_same_request_is_the_same_payment_and_one_provider_object(self, setup):
        host.add_invoice("inv-1")
        first, created = _create()
        again, created_again = _create()
        assert created and not created_again and first.pk == again.pk
        assert MockProviderObject.objects.count() == 1

    def test_same_key_for_a_different_request_is_refused(self, setup):
        host.add_invoice("inv-1")
        host.add_invoice("inv-2")
        _create()
        with pytest.raises(payments.PaymentError) as exc:
            _create(keys=("inv-2",))
        assert exc.value.key == "error.409.idempotency_key_reused"

    def test_a_changed_total_is_refused_with_the_new_numbers(self, setup):
        host.add_invoice("inv-1", amount=450000)
        with pytest.raises(payments.PaymentError) as exc:
            _create(expected_amount_minor=400000)
        assert exc.value.status == 409 and exc.value.data["amount_minor"] == 450000
        assert Payment.objects.count() == 0

    def test_someone_elses_reference_is_not_payable(self, setup):
        host.add_invoice("inv-1", payers=("u-owner",))
        with pytest.raises(payments.PaymentError) as exc:
            _create(payer="u-stranger")
        assert exc.value.key == "error.409.reference_not_payable"
        assert exc.value.data["items"][0]["reason"] == "forbidden"

    def test_an_unmeasured_quote_creates_nothing(self, setup, settings):
        settings.STAPEL_BILLING = {**settings.STAPEL_BILLING, "REFERENCE_TYPES": {
            host.REFERENCE_TYPE: {"quote_callable": "stapel_billing.tests.payment_host.quote_returning_none"}}}
        with pytest.raises(payments.PaymentError) as exc:
            _create()
        assert exc.value.status == 503 and Payment.objects.count() == 0

    def test_two_recipients_cannot_share_a_payment(self, setup):
        host.add_invoice("inv-1", scope=host.SCOPE_A)
        host.add_invoice("inv-2", scope=host.SCOPE_B)
        with pytest.raises(payments.PaymentError) as exc:
            _create(keys=("inv-1", "inv-2"))
        assert exc.value.key == "error.400.payment_items_mixed"

    def test_a_scope_without_a_merchant_takes_no_payment(self, setup):
        host.add_invoice("inv-1", scope="ws-unconfigured")
        with pytest.raises(payments.PaymentError) as exc:
            _create()
        assert exc.value.data["reason"] == "not_configured"

    def test_the_mock_refuses_outside_the_prototype_stage(self, setup, settings):
        settings.STAPEL_POSTURE = host.LIVE
        host.add_invoice("inv-1")
        with pytest.raises(payments.PaymentError) as exc:
            _create()
        assert exc.value.data["reason"] == "mock_outside_prototype"

    def test_a_method_the_recipient_does_not_offer_is_refused(self, setup):
        host.add_invoice("inv-1", scope=host.SCOPE_B)
        with pytest.raises(payments.PaymentError) as exc:
            _create(method="sberpay")
        assert exc.value.key == "error.400.payment_method_unavailable"

    def test_return_url_allowlist_and_app_deep_link(self, setup):
        host.add_invoice("inv-1")
        p, _ = _create(return_url="acme://payments/done")
        assert p.return_url == "acme://payments/done"
        with pytest.raises(payments.PaymentError) as exc:
            _create(key="k-2", return_url="https://evil.example/x")
        assert exc.value.key == "error.400.redirect_url_not_allowed"


# ─── A provider end to end (the provider-neutral fake) ───────────────


class TestProviderFlow:
    def test_create_sends_the_request_once_with_the_payment_id_as_key(self, setup, fake):
        host.add_invoice("inv-1", scope=host.SCOPE_B, amount=450000)
        p, _ = _create(key="k-fk")
        (call,) = fake.ops("create")
        assert call["key"] == str(p.id)
        assert (call["account"], call["secret"]) == (host.SHOP_B, host.SECRET_B)
        obj = fake.objects[p.provider_ref]
        assert (obj["amount_minor"], obj["currency"], obj["payment_id"]) == (450000, "RUB", str(p.id))
        assert len(p.provider_ref) == 36 and p.status == "pending"
        assert p.confirmation["url"].endswith(p.provider_ref)

    def test_callback_refetches_and_completes_once(self, setup, fake, events):
        host.add_invoice("inv-1", scope=host.SCOPE_B)
        p, _ = _create(key="k-fk")
        fake.set_status(p.provider_ref, "succeeded")
        assert _callback(fake, p.provider_ref) == (200, "applied")
        assert _callback(fake, p.provider_ref) == (200, "duplicate")
        p.refresh_from_db()
        assert p.status == "succeeded" and p.succeeded_at is not None
        completed = [pl for n, pl in _ref_events(events) if n == "payment.completed"]
        assert len(completed) == 1
        assert completed[0]["reference_type"] == host.REFERENCE_TYPE
        assert completed[0]["amount"] == "4500.00"
        assert len(fake.ops("fetch")) == 2  # every callback is verified by a fetch

    def test_the_callback_is_only_a_pointer(self, setup, fake, events):
        host.add_invoice("inv-1", scope=host.SCOPE_B)
        p, _ = _create(key="k-fk")
        status, outcome = _callback(fake, p.provider_ref)
        p.refresh_from_db()
        assert (status, outcome) == (200, "duplicate")
        assert p.status == "pending" and not _ref_events(events)

    def test_a_callback_failing_the_transport_check_is_rejected(self, setup, fake, events):
        host.add_invoice("inv-1", scope=host.SCOPE_B)
        p, _ = _create(key="k-fk")
        fake.set_status(p.provider_ref, "succeeded")
        assert _callback(fake, p.provider_ref, signature="forged") == (403, "rejected")
        p.refresh_from_db()
        assert p.status == "pending"
        assert PaymentProviderEvent.objects.filter(outcome="rejected", source_ip=CALLBACK_IP).exists()

    def test_an_unknown_provider_name_is_404(self, setup):
        assert payments.handle_callback("nope", body=b"{}", headers={}, source_ip=CALLBACK_IP)[0] == 404

    def test_callback_before_the_create_answer_and_a_retry_create_nothing_twice(self, setup, fake, events):
        host.add_invoice("inv-1", scope=host.SCOPE_B)
        fake.fail_next = ["lost"]
        with pytest.raises(payments.PaymentError) as exc:
            _create(key="k-lost")
        assert exc.value.status == 502
        p = Payment.objects.get()
        assert p.status == "created" and not p.provider_ref and p.last_error
        (pid,) = fake.objects
        fake.set_status(pid, "succeeded")
        assert _callback(fake, pid, payment_id=str(p.id)) == (200, "applied")
        p.refresh_from_db()
        assert p.provider_ref == pid and p.status == "succeeded"
        again, created = _create(key="k-lost")
        assert not created and again.pk == p.pk and len(fake.objects) == 1
        assert [n for n, _ in _ref_events(events)] == ["payment.completed"]

    def test_late_success_after_expiry(self, setup, fake, events):
        host.add_invoice("inv-1", scope=host.SCOPE_B)
        p, _ = _create(key="k-late")
        fake.set_status(p.provider_ref, "expired", reason="expired_on_confirmation")
        _callback(fake, p.provider_ref)
        p.refresh_from_db()
        assert p.status == "expired" and p.status_reason == "expired_on_confirmation"
        fake.set_status(p.provider_ref, "succeeded")
        assert _callback(fake, p.provider_ref) == (200, "review")
        p.refresh_from_db()
        assert (p.status, p.needs_review, p.review_reason) == ("succeeded", True, "late_success")
        assert [n for n, _ in _ref_events(events)] == ["payment.failed", "payment.needs_review"]

    def test_polling_recovers_a_lost_callback(self, setup, fake, events):
        host.add_invoice("inv-1", scope=host.SCOPE_B)
        p, _ = _create(key="k-poll")
        fake.set_status(p.provider_ref, "succeeded")
        Payment.objects.filter(pk=p.pk).update(next_check_at=timezone.now() - timedelta(seconds=1))
        report = payments.poll_payments()
        assert report["checked"] == 1 and report["changed"] == 1 and not report["truncated"]
        p.refresh_from_db()
        assert p.status == "succeeded" and p.next_check_at is None
        assert [n for n, _ in _ref_events(events)] == ["payment.completed"]

    def test_polling_through_an_outage_records_no_verdict(self, setup, fake, events):
        host.add_invoice("inv-1", scope=host.SCOPE_B)
        p, _ = _create(key="k-down")
        Payment.objects.filter(pk=p.pk).update(next_check_at=timezone.now() - timedelta(seconds=1))
        fake.fail_next = ["transport"]
        report = payments.poll_payments()
        assert report["unavailable"] == 1
        p.refresh_from_db()
        assert p.status == "pending" and "connection reset" in p.last_error
        assert p.next_check_at > timezone.now()
        assert not _ref_events(events)

    def test_polling_resumes_a_create_whose_answer_was_lost(self, setup, fake):
        host.add_invoice("inv-1", scope=host.SCOPE_B)
        fake.fail_next = ["transport"]
        with pytest.raises(payments.PaymentError):
            _create(key="k-resume")
        Payment.objects.update(next_check_at=timezone.now() - timedelta(seconds=1))
        payments.poll_payments()
        p = Payment.objects.get()
        assert p.provider_ref and p.status == "pending" and len(fake.objects) == 1

    def test_a_provider_refusal_is_a_failed_payment(self, setup, fake, events):
        host.add_invoice("inv-1", scope=host.SCOPE_B)
        fake.fail_next = ["reject"]
        p, _ = _create(key="k-400")
        assert p.status == "failed" and p.status_reason == "provider_rejected:invalid_request"

    def test_a_held_payment_is_captured_by_default(self, setup, fake, events):
        host.add_invoice("inv-1", scope=host.SCOPE_B)
        p, _ = _create(key="k-cap")
        fake.set_status(p.provider_ref, "pending", held=True)
        _callback(fake, p.provider_ref)
        p.refresh_from_db()
        assert p.status == "succeeded"
        assert fake.ops("capture")[0]["key"] == f"{p.id}.capture"

    def test_a_held_payment_can_be_left_to_expire(self, setup, fake, settings, events):
        settings.STAPEL_BILLING = {**settings.STAPEL_BILLING, "HELD_PAYMENT_POLICY": "wait"}
        host.add_invoice("inv-1", scope=host.SCOPE_B)
        p, _ = _create(key="k-wait")
        fake.set_status(p.provider_ref, "pending", held=True)
        _callback(fake, p.provider_ref)
        p.refresh_from_db()
        assert p.status == "pending"
        assert not fake.ops("capture")

    def test_a_held_payment_for_another_amount_is_not_captured(self, setup, fake, events):
        host.add_invoice("inv-1", scope=host.SCOPE_B)
        p, _ = _create(key="k-heldmm")
        fake.set_status(p.provider_ref, "pending", held=True, amount_minor=440000)
        _callback(fake, p.provider_ref)
        p.refresh_from_db()
        assert p.needs_review and p.review_reason == "held_amount_mismatch"
        assert not fake.ops("capture")

    def test_amount_mismatch_from_the_provider(self, setup, fake, events):
        host.add_invoice("inv-1", scope=host.SCOPE_B)
        p, _ = _create(key="k-mm")
        fake.set_status(p.provider_ref, "succeeded", amount_minor=440000)
        assert _callback(fake, p.provider_ref) == (200, "review")
        p.refresh_from_db()
        assert p.review_reason == "amount_mismatch" and p.provider_amount_minor == 440000


# ─── Merchants: isolation and secrets ─────────────────────────────────


class TestMerchants:
    def test_each_scope_is_served_with_its_own_credentials(self, setup, fake, settings):
        settings.STAPEL_BILLING = _with_fake(host.billing_settings(
            settings.STAPEL_BILLING, provider_a="fake", provider_b="fake"))
        host.add_invoice("inv-a", scope=host.SCOPE_A)
        host.add_invoice("inv-b", scope=host.SCOPE_B)
        pa, _ = _create(keys=("inv-a",), key="ka")
        pb, _ = _create(keys=("inv-b",), key="kb")
        creds = [(c["account"], c["secret"]) for c in fake.ops("create")]
        assert creds == [(host.SHOP_A, host.SECRET_A), (host.SHOP_B, host.SECRET_B)]
        fake.set_status(pb.provider_ref, "succeeded")
        _callback(fake, pb.provider_ref)
        assert fake.ops("fetch")[-1]["account"] == host.SHOP_B
        assert (pa.merchant_account_id, pb.merchant_account_id) == (host.SHOP_A, host.SHOP_B)

    def test_a_callback_for_another_merchants_object_settles_nothing(self, setup, fake, settings, events):
        settings.STAPEL_BILLING = _with_fake(host.billing_settings(
            settings.STAPEL_BILLING, provider_a="fake", provider_b="fake"))
        host.add_invoice("inv-a", scope=host.SCOPE_A)
        host.add_invoice("inv-b", scope=host.SCOPE_B)
        pa, _ = _create(keys=("inv-a",), key="ka")
        pb, _ = _create(keys=("inv-b",), key="kb")
        fake.set_status(pa.provider_ref, "succeeded")
        # A pointer to A's object that claims to be B's payment.
        assert _callback(fake, pa.provider_ref, payment_id=str(pb.id)) == (200, "applied")
        pa.refresh_from_db()
        pb.refresh_from_db()
        assert (pa.status, pb.status) == ("succeeded", "pending")
        assert [p["payment_id"] for _, p in _ref_events(events)] == [str(pa.id)]

    def test_money_received_by_another_account_is_flagged(self, setup, fake, events):
        host.add_invoice("inv-1", scope=host.SCOPE_B)
        p, _ = _create(key="k-other-shop")
        Payment.objects.filter(pk=p.pk).update(merchant_account_id=host.SHOP_A)
        fake.set_status(p.provider_ref, "succeeded")
        _callback(fake, p.provider_ref)
        p.refresh_from_db()
        assert p.review_reason == "recipient_mismatch"

    def test_secrets_reach_neither_the_database_nor_the_log(self, setup, fake, caplog):
        caplog.set_level(logging.DEBUG)
        host.add_invoice("inv-1", scope=host.SCOPE_B)
        fake.fail_next = ["transport"]
        with pytest.raises(payments.PaymentError):
            _create(key="k-sec")
        _create(key="k-sec")
        merchant = resolve_merchant(host.SCOPE_B)
        assert host.SECRET_B not in repr(merchant)
        dumped = " ".join(
            str(v) for row in [*Payment.objects.values(), *PaymentProviderEvent.objects.values()]
            for v in row.values()
        )
        assert host.SECRET_B not in dumped and host.SECRET_A not in dumped
        assert host.SECRET_B not in caplog.text

    def test_secret_env_is_read_per_call(self, settings, monkeypatch):
        settings.STAPEL_BILLING = {**settings.STAPEL_BILLING, "MERCHANTS": {
            "*": {"provider": "fake", "account_id": "100500", "secret_env": "ACME_SHOP_SECRET"}}}
        monkeypatch.setenv("ACME_SHOP_SECRET", "live_one")
        assert resolve_merchant("any").secret == "live_one"
        monkeypatch.setenv("ACME_SHOP_SECRET", "live_two")
        assert resolve_merchant("any").secret == "live_two"

    def test_a_custom_resolver_is_used(self, settings):
        settings.STAPEL_BILLING = {**settings.STAPEL_BILLING,
                                   "MERCHANT_RESOLVER": lambda scope: Merchant(provider="mock", account_id=scope)}
        assert resolve_merchant("ws-9").account_id == "ws-9"


# ─── Refunds and settlement ───────────────────────────────────────────


class TestRefundsAndSettlement:
    def _paid(self, fake, key="k-ref"):
        host.add_invoice("inv-1", scope=host.SCOPE_B)
        p, _ = _create(key=key)
        fake.set_status(p.provider_ref, "succeeded")
        _callback(fake, p.provider_ref)
        p.refresh_from_db()
        return p

    def test_refund_is_idempotent_on_its_key(self, setup, fake, events):
        p = self._paid(fake)
        r1 = payments.refund_payment(p.id, idempotency_key="r-1", amount_minor=100000)
        r2 = payments.refund_payment(p.id, idempotency_key="r-1", amount_minor=100000)
        assert r1.pk == r2.pk and r1.status == "succeeded"
        assert len(fake.ops("refund")) == 1
        assert fake.ops("refund")[0]["key"] == str(r1.id)
        p.refresh_from_db()
        assert p.refunded_minor == 100000
        assert [n for n, _ in _ref_events(events)][-1] == "payment.refunded"

    def test_the_refund_fact_keeps_its_shape(self, setup, fake, events):
        """The reference shape of payment.refunded: amount_cents is the
        payment total, refund_amount_minor this refund. Pinned key by key so
        a change to the credit shape cannot move it."""
        p = self._paid(fake)
        payments.refund_payment(p.id, idempotency_key="r-shape", amount_minor=100000)
        [payload] = [pl for n, pl in _ref_events(events) if n == "payment.refunded"]
        assert sorted(payload) == sorted([
            "amount", "amount_cents", "amount_minor", "created_at", "currency",
            "items", "method", "payment_id", "provider", "provider_ref",
            "reference_key", "reference_type", "refund_amount_minor", "simulated",
            "refund_id", "refunded_minor", "scope_key", "status", "test", "user_id",
            "recipient_name", "desk_ref", "funds_captured",
        ])
        assert payload["amount_cents"] == payload["amount_minor"] == p.amount_minor
        assert payload["refund_amount_minor"] == 100000
        assert payload["refunded_minor"] == 100000

    def test_more_than_was_paid_is_refused(self, setup, fake):
        p = self._paid(fake)
        with pytest.raises(payments.PaymentError) as exc:
            payments.refund_payment(p.id, idempotency_key="r-2", amount_minor=450001)
        assert exc.value.data["refundable_minor"] == 450000

    def test_only_a_succeeded_payment_is_refundable(self, setup):
        host.add_invoice("inv-1")
        p, _ = _create()
        with pytest.raises(payments.PaymentError) as exc:
            payments.refund_payment(p.id, idempotency_key="r-3")
        assert exc.value.key == "error.409.payment_not_refundable"

    def test_settlement_is_recorded(self, setup, fake):
        p = self._paid(fake)
        payments.record_settlement(p.id, "needs_review", "overpaid")
        p.refresh_from_db()
        assert (p.settlement_status, p.settlement_reason) == ("needs_review", "overpaid")
        with pytest.raises(payments.PaymentError):
            payments.record_settlement(p.id, "paid")


# ─── Mock provider driving ────────────────────────────────────────────


class TestMock:
    @pytest.mark.parametrize("outcome,status,review", [
        ("succeeded", "succeeded", False),
        ("failed", "failed", False),
        ("cancelled", "cancelled", False),
        ("expired", "expired", False),
        ("pending", "pending", False),
        ("late_success", "succeeded", True),
        ("amount_mismatch", "succeeded", True),
    ])
    def test_outcomes(self, setup, events, outcome, status, review):
        host.add_invoice("inv-1")
        p, _ = _create()
        payments.drive_mock(p, outcome)
        p.refresh_from_db()
        assert (p.status, p.needs_review) == (status, review)
        assert p.simulated and p.provider == "mock"

    def test_a_silent_success_is_found_by_polling(self, setup, events):
        host.add_invoice("inv-1")
        p, _ = _create()
        assert payments.drive_mock(p, "succeeded_silently") == "silent"
        p.refresh_from_db()
        assert p.status == "pending"
        Payment.objects.filter(pk=p.pk).update(next_check_at=timezone.now() - timedelta(seconds=1))
        payments.poll_payments()
        p.refresh_from_db()
        assert p.status == "succeeded"
        completed = [pl for n, pl in _ref_events(events) if n == "payment.completed"]
        assert completed[0]["simulated"] is True

    def test_the_mock_is_unreachable_outside_the_prototype(self, setup, settings):
        host.add_invoice("inv-1")
        p, _ = _create()
        settings.STAPEL_POSTURE = host.LIVE
        with pytest.raises(payments.PaymentError) as exc:
            payments.drive_mock(p, "succeeded")
        assert exc.value.status == 404


# ─── Neighbours ───────────────────────────────────────────────────────


def test_the_credit_receipt_subscriber_ignores_reference_payments(setup, events, caplog):
    caplog.set_level(logging.ERROR)
    host.add_invoice("inv-1")
    host.add_invoice("inv-2")
    p, _ = _create()
    payments.drive_mock(p, "succeeded")
    payments.drive_mock(_create(key="k-f", keys=("inv-2",))[0], "failed")
    assert "payment.completed without" not in caplog.text
    assert "payment.failed without" not in caplog.text


def test_erasure_pseudonymises_the_payer_and_keeps_the_payment(setup, user):
    from stapel_billing.gdpr import erase_subject

    host.add_invoice("inv-1")
    p, _ = _create(payer=str(user.id))
    counts = erase_subject("account", user.id)
    assert counts["payments"] == 1
    p.refresh_from_db()
    assert p.payer_id.startswith("erased:") and p.amount_minor == 450000


def test_system_checks(setup, settings):
    from stapel_billing.checks import check_reference_payments, check_route_axes

    ids = {f.id for f in check_reference_payments(None)}
    assert "stapel_billing.W107" in ids and "stapel_billing.E107" not in ids
    settings.STAPEL_POSTURE = host.LIVE
    ids = {f.id for f in check_reference_payments(None)}
    assert "stapel_billing.E107" in ids
    settings.CELERY_BEAT_SCHEDULE = {"x": {"task": "other"}}
    ids = {f.id for f in check_route_axes(None)}
    assert "stapel_billing.E112" in ids
    settings.STAPEL_BILLING = {**settings.STAPEL_BILLING, "REFERENCE_TYPES": {"t": {}}}
    assert "stapel_billing.E109" in {f.id for f in check_reference_payments(None)}


def test_an_unsubmitted_payment_is_not_resubmitted_after_the_key_window(setup, fake):
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    fake.fail_next = ["transport"]
    with pytest.raises(payments.PaymentError):
        _create(key="k-old")
    Payment.objects.update(created_at=timezone.now() - timedelta(hours=24),
                           next_check_at=timezone.now() - timedelta(seconds=1))
    calls_before = len(fake.calls)
    payments.poll_payments()
    p = Payment.objects.get()
    assert len(fake.calls) == calls_before and not fake.objects
    # Not left open for ever: the intent expires with its own reason.
    assert p.status == "expired" and p.next_check_at is None
    assert p.status_reason == payments.REASON_PROVIDER_UNCONFIRMED
