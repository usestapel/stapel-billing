"""0.26.1: a host that sells no credits, refunds that finish, single-only types.

* ``PAYMENT_PROVIDER = None`` — the honest "no credit-purchase provider"
  state: the boot check is clean, every credit-purchase entry point refuses
  with ``error.501.credit_purchases_disabled``, wallets and reference
  payments work.
* A pending refund is finalised from the provider's refund object
  (``fetch_refund``) — after the refund callback and by the polling job —
  exactly once; a refund that ends cancelled is recorded and announced.
* A reference type declared ``single_item_only`` is refused in a multi-item
  payment instead of being paid and never settled.
* ``payments/{id}/refund`` answers 404 to a caller who cannot see the
  payment, like ``payments/{id}``.
"""

from datetime import timedelta

import pytest
from django.contrib.auth import get_user_model
from django.core import checks as django_checks
from django.core.management import CommandError, call_command
from django.utils import timezone
from rest_framework.test import APIClient

from stapel_billing import payments, services
from stapel_billing.models import Payment, PaymentRefund, Subscription
from stapel_billing.providers.base import CreditPurchasesDisabled, ProviderNotConfiguredError
from stapel_billing.tests import payment_host as host
from stapel_billing.tests.fake_provider import SIGNATURE_HEADER, SIGNATURE_OK, STATE

API = "/billing/api"
CALLBACK_IP = "192.0.2.10"
FAKE = {"fake": "stapel_billing.tests.fake_provider.FakeProvider"}

_SEEN: list = []
_SUBSCRIBED = False
_NAMES = ("payment.completed", "payment.failed", "payment.needs_review",
          "payment.refunded", "payment.refund_failed")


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


def _names(seen):
    return [n for n, p in seen if p.get("payment_id")]


def _ids(tag):
    return {issue.id for issue in django_checks.run_checks(tags=[tag])}


def _client(username, *, staff=False):
    user = get_user_model().objects.create_user(username=username, password="pw", is_staff=staff)
    client = APIClient()
    client.force_authenticate(user=user)
    return client, user


@pytest.fixture
def no_stripe_keys(settings, monkeypatch):
    monkeypatch.delenv("STRIPE_SECRET_KEY", raising=False)
    monkeypatch.delenv("STRIPE_WEBHOOK_SECRET", raising=False)
    settings.STRIPE_SECRET_KEY = ""
    settings.STRIPE_WEBHOOK_SECRET = ""
    return settings


@pytest.fixture
def no_credits(no_stripe_keys, settings, db):
    """A reference-payments-only host: no credit provider, a mock merchant."""
    host.reset()
    conf = host.billing_settings(settings.STAPEL_BILLING)
    conf.update({"PAYMENT_PROVIDER": None, "REFERENCE_PROVIDERS": FAKE})
    conf.pop("ALLOW_UNCONFIGURED_PAYMENT_PROVIDER", None)
    settings.STAPEL_BILLING = conf
    settings.STAPEL_POSTURE = host.PROTOTYPE
    return settings


@pytest.fixture
def setup(settings, db):
    host.reset()
    settings.STAPEL_BILLING = {**host.billing_settings(settings.STAPEL_BILLING),
                               "REFERENCE_PROVIDERS": FAKE}
    settings.STAPEL_POSTURE = host.PROTOTYPE
    return settings


@pytest.fixture
def fake():
    STATE.reset()
    return STATE


# ─── Boot check matrix ────────────────────────────────────────────────


class TestBootMatrix:
    def test_default_provider_without_keys_fails_the_boot(self, no_stripe_keys, settings):
        settings.STAPEL_BILLING = {}
        assert "stapel_billing.E104" in _ids(django_checks.Tags.compatibility)

    def test_explicit_none_is_clean(self, no_stripe_keys, settings):
        settings.STAPEL_BILLING = {"PAYMENT_PROVIDER": None}
        ids = _ids(django_checks.Tags.compatibility)
        assert not {"stapel_billing.E103", "stapel_billing.E104", "stapel_billing.W104"} & ids

    def test_explicit_none_as_a_flat_setting_is_clean(self, no_stripe_keys, settings):
        settings.STAPEL_BILLING = {}
        settings.PAYMENT_PROVIDER = None
        assert "stapel_billing.E104" not in _ids(django_checks.Tags.compatibility)

    def test_configured_stripe_is_clean(self, no_stripe_keys, settings):
        pytest.importorskip("stripe")
        settings.STAPEL_BILLING = {"STRIPE_SECRET_KEY": "sk_test_51Hx0000000000000000000000"}
        assert "stapel_billing.E104" not in _ids(django_checks.Tags.compatibility)

    def test_an_environment_variable_cannot_switch_credits_off(self, no_stripe_keys, settings,
                                                               monkeypatch):
        settings.STAPEL_BILLING = {}
        monkeypatch.setenv("PAYMENT_PROVIDER", "")
        monkeypatch.setenv("STAPEL_BILLING_PAYMENT_PROVIDER", "")
        assert "stapel_billing.E104" in _ids(django_checks.Tags.compatibility)


# ─── No credit provider: every credit entry point refuses ────────────


class TestNoCreditProvider:
    def _assert_501(self, resp):
        assert resp.status_code == 501, resp.content
        assert resp.json()["localizable_error"] == "error.501.credit_purchases_disabled"

    def test_checkout(self, no_credits):
        client, _ = _client("buyer")
        self._assert_501(client.post(f"{API}/checkout", {"package": "starter"}, format="json"))

    def test_simulated_checkout(self, no_credits):
        client, _ = _client("staffer", staff=True)
        self._assert_501(client.post(f"{API}/checkout/simulate", {"package": "starter"},
                                     format="json"))

    def test_portal(self, no_credits):
        client, user = _client("buyer")
        Subscription.objects.create(user=user, stripe_customer_id="cus_Q1w2E3r4T5y6U7")
        self._assert_501(client.get(f"{API}/portal"))

    def test_subscription_cancel(self, no_credits):
        client, user = _client("buyer")
        Subscription.objects.create(user=user, plan="pro", status="active",
                                    stripe_subscription_id="sub_1Q2w3E4r5T6y7U8i")
        self._assert_501(client.post(f"{API}/subscription/cancel"))
        assert Subscription.objects.get(user=user).cancelled_at is None

    def test_credit_webhook(self, no_credits):
        resp = APIClient().post(f"{API}/webhooks/stripe", data=b'{"id": "evt_1"}',
                                content_type="application/json",
                                HTTP_STRIPE_SIGNATURE="t=1,v1=00")
        self._assert_501(resp)
        from stapel_billing.models import StripeWebhookEvent

        assert not StripeWebhookEvent.objects.exists()

    def test_service_calls_raise_the_typed_refusal(self, no_credits):
        with pytest.raises(CreditPurchasesDisabled):
            services.get_provider()
        with pytest.raises(CreditPurchasesDisabled):
            services.create_checkout_session(user=None, package="starter", plan=None,
                                             success_url="https://app.example.com/s",
                                             cancel_url="https://app.example.com/c")
        with pytest.raises(CreditPurchasesDisabled):
            services.cancel_provider_subscription("sub_1Q2w3E4r5T6y7U8i")
        with pytest.raises(CreditPurchasesDisabled):
            services.verify_stripe_signature(b"{}", "")
        # A caller that only knows the older refusal still refuses (fail closed).
        assert issubclass(CreditPurchasesDisabled, ProviderNotConfiguredError)

    def test_reconcile_command_refuses(self, no_credits):
        with pytest.raises(CommandError, match="sells no credits"):
            call_command("billing_reconcile_subscriptions", "--dry-run")

    def test_wallet_and_subscription_reads_work(self, no_credits):
        client, _ = _client("reader")
        assert client.get(f"{API}/wallet").status_code == 200
        assert client.get(f"{API}/subscription").status_code == 200
        assert client.get(f"{API}/products").status_code == 200

    def test_reference_payment_flow_with_the_mock_merchant(self, no_credits, events):
        host.add_invoice("inv-1")
        payer, user = _client("payer")
        resp = payer.post(f"{API}/v1/payments", {
            "items": [{"reference_type": host.REFERENCE_TYPE, "reference_key": "inv-1"}],
            "method": "sbp", "idempotency_key": "k-1",
        }, format="json")
        assert resp.status_code == 201, resp.content
        pid = resp.json()["id"]
        moved = payer.post(f"{API}/v1/payments/{pid}/mock", {"outcome": "succeeded"}, format="json")
        assert moved.status_code == 200, moved.content
        assert Payment.objects.get(pk=pid).status == "succeeded"
        assert _names(events) == ["payment.completed"]
        refund = payments.refund_payment(pid, idempotency_key="r-1", amount_minor=100000)
        assert refund.status == "succeeded"
        assert _names(events)[-1] == "payment.refunded"


# ─── Pending refunds are finalised ────────────────────────────────────


def _paid(fake, key="k-1", amount=450000):
    host.add_invoice("inv-1", scope=host.SCOPE_B, amount=amount)
    p, _ = payments.create_payment(
        payer_id="u-1", items=[{"reference_type": host.REFERENCE_TYPE, "reference_key": "inv-1"}],
        method="sbp", idempotency_key=key,
    )
    fake.set_status(p.provider_ref, "succeeded")
    payments.refresh_payment(p)
    p.refresh_from_db()
    assert p.status == "succeeded"
    return p


def _refund_callback(fake, rid, **kw):
    return payments.handle_callback(
        "fake", body=fake.refund_notification(rid, **kw),
        headers={SIGNATURE_HEADER: SIGNATURE_OK}, source_ip=CALLBACK_IP,
    )


def _age(refund, seconds):
    past = timezone.now() - timedelta(seconds=seconds)
    PaymentRefund.objects.filter(pk=refund.pk).update(created_at=past, updated_at=past)


class TestRefundFinalisation:
    def test_callback_refetches_and_finalises_exactly_once(self, setup, fake, events):
        p = _paid(fake)
        fake.refund_status = "pending"
        refund = payments.refund_payment(p.id, idempotency_key="r-1", amount_minor=100000)
        assert refund.status == "pending" and refund.provider_ref
        assert "payment.refunded" not in _names(events)

        fake.set_refund(refund.provider_ref, "succeeded")
        assert _refund_callback(fake, refund.provider_ref) == (200, "applied")
        assert fake.ops("fetch_refund"), "the refund must be re-fetched"
        assert _refund_callback(fake, refund.provider_ref) == (200, "duplicate")
        _age(refund, 3600)
        report = payments.poll_payments()
        assert report["refunds_due"] == 0

        refund.refresh_from_db()
        p.refresh_from_db()
        assert refund.status == "succeeded" and p.refunded_minor == 100000
        assert _names(events).count("payment.refunded") == 1

    def test_callback_body_is_never_believed(self, setup, fake, events):
        p = _paid(fake)
        fake.refund_status = "pending"
        refund = payments.refund_payment(p.id, idempotency_key="r-1", amount_minor=100000)
        # The notification claims success; the provider object says pending.
        assert _refund_callback(fake, refund.provider_ref) == (200, "pending")
        refund.refresh_from_db()
        assert refund.status == "pending"
        assert "payment.refunded" not in _names(events)

    def test_callback_naming_another_payment_is_rejected(self, setup, fake):
        p = _paid(fake)
        fake.refund_status = "pending"
        refund = payments.refund_payment(p.id, idempotency_key="r-1", amount_minor=100000)
        fake.set_refund(refund.provider_ref, "succeeded")
        other = "1ddd77af-0bd7-500d-895b-c475c55fdefc"
        assert _refund_callback(fake, refund.provider_ref, payment_ref=other) == (200, "rejected")
        refund.refresh_from_db()
        assert refund.status == "pending"

    def test_unknown_refund_callback_is_acknowledged(self, setup, fake):
        _paid(fake)
        assert _refund_callback(fake, "2eee88b0-1ce8-600e-996c-d586d66eef0d",
                                payment_ref="x") == (200, "unmatched")

    def test_polling_finds_a_cancelled_refund_and_announces_it(self, setup, fake, events):
        p = _paid(fake)
        fake.refund_status = "pending"
        refund = payments.refund_payment(p.id, idempotency_key="r-1", amount_minor=450000)
        fake.set_refund(refund.provider_ref, "canceled", reason="rejected_by_payee")
        _age(refund, 600)
        report = payments.poll_payments()
        assert report["refunds_checked"] == 1 and report["refunds_changed"] == 1
        refund.refresh_from_db()
        assert refund.status == "failed" and refund.reason == "rejected_by_payee"
        failed = [pl for n, pl in events if n == "payment.refund_failed"]
        assert len(failed) == 1
        assert failed[0]["refund_id"] == str(refund.id)
        assert failed[0]["refund_status"] == "canceled"
        assert failed[0]["refunded_minor"] == 0
        assert "payment.refunded" not in _names(events)
        # The amount is refundable again.
        again = payments.refund_payment(p.id, idempotency_key="r-2")
        assert again.amount_minor == 450000

    def test_a_refund_the_provider_rejects_at_once_is_announced(self, setup, fake, events):
        p = _paid(fake)
        fake.fail_next.append("reject")
        refund = payments.refund_payment(p.id, idempotency_key="r-1", amount_minor=100000)
        assert refund.status == "failed"
        assert refund.reason == "provider_rejected:invalid_request"
        assert _names(events).count("payment.refund_failed") == 1

    def test_lost_create_answer_is_resent_with_its_key_by_the_poll(self, setup, fake, events):
        p = _paid(fake)
        fake.fail_next.append("lost")
        with pytest.raises(payments.PaymentError):
            payments.refund_payment(p.id, idempotency_key="r-1", amount_minor=100000)
        refund = PaymentRefund.objects.get(payment=p)
        assert refund.provider_ref == "" and len(fake.refunds) == 1
        _age(refund, 600)
        payments.poll_payments()
        refund.refresh_from_db()
        assert refund.status == "succeeded" and len(fake.refunds) == 1
        assert {c["key"] for c in fake.ops("refund")} == {str(refund.id)}
        assert _names(events).count("payment.refunded") == 1

    def test_polling_backs_off_and_gives_up_loudly(self, setup, fake, caplog):
        setup.STAPEL_BILLING = {**setup.STAPEL_BILLING, "PAYMENT_POLL_TAIL_SECONDS": 0}
        p = _paid(fake)
        fake.refund_status = "pending"
        refund = payments.refund_payment(p.id, idempotency_key="r-1", amount_minor=100000)
        _age(refund, 30)  # younger than the first interval
        assert payments.poll_payments()["refunds_due"] == 0
        _age(refund, 4 * 24 * 3600)  # past the give-up horizon
        with caplog.at_level("ERROR"):
            payments.poll_payments()
        assert "polling stops" in caplog.text
        refund.refresh_from_db()
        assert refund.status == "pending" and refund.poll_gave_up_at is not None
        assert refund.next_check_at is None
        p.refresh_from_db()
        assert (p.needs_review, p.review_reason) == (True, "poll_gave_up")
        _age(refund, 5 * 24 * 3600)
        assert payments.poll_payments()["refunds_due"] == 0

    def test_a_refund_refused_for_a_missing_merchant_is_never_sent_later(self, setup, fake,
                                                                          settings, events):
        # The caller is told "payments unavailable"; the provider was never
        # asked. Nothing may send that refund behind the caller's back once
        # the merchant is back (they may have refunded by other means).
        p = _paid(fake)
        merchants = settings.STAPEL_BILLING["MERCHANTS"]
        saved = merchants.pop(host.SCOPE_B)
        with pytest.raises(payments.PaymentError) as exc:
            payments.refund_payment(p.id, idempotency_key="r-1", amount_minor=100000)
        assert exc.value.status == 409
        merchants[host.SCOPE_B] = saved
        past = timezone.now() - timedelta(seconds=600)
        PaymentRefund.objects.filter(payment=p).update(created_at=past, updated_at=past)
        payments.poll_payments()
        assert not PaymentRefund.objects.filter(payment=p).exists()
        assert fake.ops("refund") == []
        p.refresh_from_db()
        assert p.refunded_minor == 0
        assert "payment.refunded" not in _names(events)

    def test_another_measured_amount_raises_review(self, setup, fake, events):
        p = _paid(fake)
        fake.refund_status = "pending"
        refund = payments.refund_payment(p.id, idempotency_key="r-1", amount_minor=100000)
        fake.set_refund(refund.provider_ref, "succeeded", measured=90000)
        assert _refund_callback(fake, refund.provider_ref) == (200, "applied")
        p.refresh_from_db()
        assert p.refunded_minor == 90000
        assert p.needs_review and p.review_reason == payments.REVIEW_REFUND_MISMATCH
        assert _names(events)[-2:] == ["payment.refunded", "payment.needs_review"]


class TestMockRefunds:
    def _paid_mock(self, settings, refund_status):
        host.add_invoice("inv-1")
        settings.STAPEL_BILLING["MERCHANTS"][host.SCOPE_A]["options"] = {
            "refund_status": refund_status}
        p, _ = payments.create_payment(
            payer_id="u-1", items=[{"reference_type": host.REFERENCE_TYPE,
                                    "reference_key": "inv-1"}],
            method="sbp", idempotency_key="m-1",
        )
        payments.drive_mock(p, "succeeded")
        return p

    def test_pending_mock_refund_succeeds_once(self, setup, events, settings):
        p = self._paid_mock(settings, "pending")
        refund = payments.refund_payment(p.id, idempotency_key="r-1", amount_minor=100000)
        assert refund.status == "pending" and refund.provider_ref.startswith("rf-")
        assert payments.drive_mock_refund(refund, "succeeded") == "applied"
        assert payments.drive_mock_refund(refund, "succeeded") == "duplicate"
        p.refresh_from_db()
        assert p.refunded_minor == 100000
        assert _names(events).count("payment.refunded") == 1
        from stapel_billing.models import MockProviderObject

        assert MockProviderObject.objects.get(provider_ref=p.provider_ref).refunded_minor == 100000

    def test_cancelled_mock_refund_found_by_polling(self, setup, events, settings):
        p = self._paid_mock(settings, "pending")
        refund = payments.refund_payment(p.id, idempotency_key="r-1", amount_minor=100000)
        assert payments.drive_mock_refund(refund, "canceled", deliver=False) == "silent"
        _age(refund, 600)
        payments.poll_payments()
        refund.refresh_from_db()
        assert refund.status == "failed" and refund.reason == "general_decline"
        assert _names(events).count("payment.refund_failed") == 1

    def test_immediate_mock_refund_is_unchanged(self, setup, events, settings):
        p = self._paid_mock(settings, "succeeded")
        refund = payments.refund_payment(p.id, idempotency_key="r-1", amount_minor=100000)
        assert refund.status == "succeeded"
        assert _names(events).count("payment.refunded") == 1


# ─── Single-only reference types ──────────────────────────────────────


SINGLE = "acme.order"


@pytest.fixture
def single_setup(setup, settings):
    settings.STAPEL_BILLING["REFERENCE_TYPES"] = {
        host.REFERENCE_TYPE: {"quote_callable": "stapel_billing.tests.payment_host.quote"},
        SINGLE: {"quote_callable": "stapel_billing.tests.payment_host.quote",
                 "single_item_only": True},
    }
    host.add_invoice("inv-1")
    host.add_invoice("inv-2")
    return settings


def _items(*pairs):
    return [{"reference_type": t, "reference_key": k} for t, k in pairs]


class TestSingleOnlyTypes:
    def test_combined_with_another_item_is_refused(self, single_setup):
        with pytest.raises(payments.PaymentError) as exc:
            payments.create_payment(payer_id="u-1", method="sbp", idempotency_key="k",
                                    items=_items((SINGLE, "inv-1"), (host.REFERENCE_TYPE, "inv-2")))
        assert exc.value.status == 400
        assert exc.value.key == "error.400.payment_items_single_only"
        assert exc.value.data == {"reference_types": [SINGLE]}
        assert not Payment.objects.exists()

    def test_two_of_the_same_single_only_type_are_refused(self, single_setup):
        with pytest.raises(payments.PaymentError):
            payments.quote_items(_items((SINGLE, "inv-1"), (SINGLE, "inv-2")), payer_id="u-1")

    def test_alone_it_is_paid_with_the_single_reference_shape(self, single_setup):
        p, created = payments.create_payment(payer_id="u-1", method="sbp", idempotency_key="k",
                                             items=_items((SINGLE, "inv-1")))
        assert created and p.items.count() == 1

    def test_host_types_stay_permissive_by_default(self, single_setup):
        p, created = payments.create_payment(
            payer_id="u-1", method="sbp", idempotency_key="k",
            items=_items((host.REFERENCE_TYPE, "inv-1"), (host.REFERENCE_TYPE, "inv-2")))
        assert created and p.items.count() == 2

    def test_http_answers_the_typed_key(self, single_setup):
        client, _ = _client("payer")
        resp = client.post(f"{API}/v1/payments", {
            "items": _items((SINGLE, "inv-1"), (host.REFERENCE_TYPE, "inv-2")),
            "method": "sbp", "idempotency_key": "k",
        }, format="json")
        assert resp.status_code == 400
        assert resp.json()["localizable_error"] == "error.400.payment_items_single_only"


# ─── Refund endpoint: no existence oracle ─────────────────────────────


def test_refund_endpoint_hides_payments_the_caller_cannot_see(setup, fake):
    host.add_invoice("inv-1", scope=host.SCOPE_B)
    payer, _ = _client("payer")
    pid = payer.post(f"{API}/v1/payments", {
        "items": _items((host.REFERENCE_TYPE, "inv-1")), "method": "sbp", "idempotency_key": "k",
    }, format="json").json()["id"]
    stranger, _ = _client("stranger")
    foreign = stranger.post(f"{API}/v1/payments/{pid}/refund", {"idempotency_key": "r"},
                            format="json")
    missing = stranger.post(f"{API}/v1/payments/00000000-0000-4000-8000-000000000000/refund",
                            {"idempotency_key": "r"}, format="json")
    assert foreign.status_code == missing.status_code == 404
    assert foreign.json()["localizable_error"] == missing.json()["localizable_error"]
    # The payer sees the payment, so "not allowed" is no secret to them.
    assert payer.post(f"{API}/v1/payments/{pid}/refund", {"idempotency_key": "r"},
                      format="json").status_code == 403


# ─── Exactly once under concurrency (PostgreSQL) ──────────────────────


@pytest.mark.skipif(not __import__("os").environ.get("STAPEL_TEST_DATABASE_URL"),
                    reason="needs a real Postgres: set STAPEL_TEST_DATABASE_URL")
@pytest.mark.django_db(transaction=True)
def test_refund_callbacks_and_poll_racing_emit_refunded_exactly_once(settings, events):
    from django.db import connection

    from stapel_billing.tests.test_reference_payments_review import _run_together

    assert connection.vendor == "postgresql"
    host.reset()
    STATE.reset()
    settings.STAPEL_BILLING = {**host.billing_settings(settings.STAPEL_BILLING),
                               "REFERENCE_PROVIDERS": FAKE}
    settings.STAPEL_POSTURE = host.PROTOTYPE
    p = _paid(STATE)
    STATE.refund_status = "pending"
    refund = payments.refund_payment(p.id, idempotency_key="r-1", amount_minor=100000)
    STATE.set_refund(refund.provider_ref, "succeeded")
    _age(refund, 600)
    fns = [
        lambda: _refund_callback(STATE, refund.provider_ref),
        lambda: _refund_callback(STATE, refund.provider_ref),
        lambda: payments.refresh_refund(PaymentRefund.objects.get(pk=refund.pk)),
        lambda: payments.poll_payments(),
    ]
    _, errors = _run_together(fns)
    assert not errors, errors
    p.refresh_from_db()
    assert p.refunded_minor == 100000
    assert [pl["refund_id"] for n, pl in events if n == "payment.refunded"] == [str(refund.id)]


@pytest.mark.skipif(not __import__("os").environ.get("STAPEL_TEST_DATABASE_URL"),
                    reason="needs a real Postgres: set STAPEL_TEST_DATABASE_URL")
@pytest.mark.django_db(transaction=True)
def test_concurrent_partial_refunds_never_exceed_the_paid_amount(settings, events):
    from django.db import connection

    from stapel_billing.tests.test_reference_payments_review import _run_together

    assert connection.vendor == "postgresql"
    host.reset()
    STATE.reset()
    settings.STAPEL_BILLING = {**host.billing_settings(settings.STAPEL_BILLING),
                               "REFERENCE_PROVIDERS": FAKE}
    settings.STAPEL_POSTURE = host.PROTOTYPE
    p = _paid(STATE, amount=450000)
    fns = [
        lambda i=i: payments.refund_payment(p.id, idempotency_key=f"r-{i}", amount_minor=300000)
        for i in range(3)
    ]
    results, errors = _run_together(fns)
    assert sum(1 for r in results if r is not None) == 1
    assert len(errors) == 2
    assert {(e.status, e.key) for e in errors} == {(409, "error.409.refund_amount_invalid")}
    p.refresh_from_db()
    assert p.refunded_minor == 300000
    assert len(STATE.ops("refund")) == 1
