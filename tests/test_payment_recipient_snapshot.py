"""The recipient and cash-desk snapshot a payment keeps from its creation.

``Payment.recipient_name`` and ``Payment.desk_ref`` are copied from the
resolved merchant in the transaction that writes the payment and never
change afterwards: not on a replay, a re-fetch, a callback or a refund, and
not when the host reconfigures the scope's merchant. Facts and the payment
resource read the row; ``payments/options`` and quotes keep reading the
live merchant.
"""

import json
from datetime import timedelta
import logging

import pytest
from django.core import checks
from django.db import connection
from django.utils import timezone
from rest_framework.test import APIClient

from stapel_billing import payments
from stapel_billing.merchants import Merchant, merchant_from_mapping
from stapel_billing import models as billing_models
from stapel_billing.models import Payment, PaymentRefund
from stapel_billing.payment_views import payment_to_dto
from stapel_billing.providers.base import ProviderPayment
from stapel_billing.tests import payment_host as host
from stapel_billing.tests.fake_provider import FakeProvider, SIGNATURE_HEADER, SIGNATURE_OK, STATE

BASE = "/billing/api/v1/payments"
DESK_1 = "desk-7f3a91"
DESK_2 = "desk-0c55e2"
OTHER_SHOP = "100888"
OTHER_SECRET = "test_Zr5tPq8wLm2nXv4bKc7dJh1fGs9aYe3oUi6Q-w0eRtY"

_SEEN: list = []
_SUBSCRIBED = False


def _subscribe():
    global _SUBSCRIBED
    if _SUBSCRIBED:
        return
    from stapel_core.comm import subscribe_action

    for name in ("payment.completed", "payment.failed", "payment.needs_review",
                 "payment.refunded", "payment.refund_failed"):
        subscribe_action(name, lambda e, n=name: _SEEN.append((n, e.payload)))
    _SUBSCRIBED = True


@pytest.fixture
def events():
    _subscribe()
    _SEEN.clear()
    return _SEEN


def _ref_events(seen):
    return [(n, p) for n, p in seen if p.get("payment_id")]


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


def _create(key="k-1", payer="u-1", ref="inv-b"):
    if ref not in host.INVOICES:
        host.add_invoice(ref, scope=host.SCOPE_B)
    return payments.create_payment(
        payer_id=payer, method="sbp", idempotency_key=key,
        items=[{"reference_type": host.REFERENCE_TYPE, "reference_key": ref}],
    )


def _callback(ref, payment_id=None):
    return payments.handle_callback(
        "fake", body=STATE.notification(ref, payment_id=payment_id),
        headers={SIGNATURE_HEADER: SIGNATURE_OK}, source_ip="192.0.2.10",
    )


def _snapshot(payment):
    payment = Payment.objects.get(pk=payment.pk)
    dto = payment_to_dto(payment)
    return (payment.recipient_name, payment.desk_ref, dto.recipient_name, dto.desk_ref)


ORIGINAL = ("Recipient B", DESK_1, "Recipient B", DESK_1)


def _reconfigure(settings):
    """The host renames the scope's merchant (same desk)."""
    _merchants(settings, recipient_name="Renamed Recipient")


def _replace_desk(settings, **more):
    """The host puts another desk behind the scope."""
    _merchants(settings, desk_ref=DESK_2, recipient_name="Renamed Recipient", **more)


# ─── Written once, at creation ───────────────────────────────────────


def test_the_snapshot_is_taken_at_creation_and_survives_reconfiguration(setup):
    payment, created = _create()
    assert created and _snapshot(payment) == ORIGINAL
    _reconfigure(setup)
    assert _snapshot(payment) == ORIGINAL


def test_a_replay_after_reconfiguration_returns_the_original_payment(setup):
    payment, _ = _create(key="k-replay")
    _replace_desk(setup, account_id=OTHER_SHOP, secret=OTHER_SECRET)
    again, created = _create(key="k-replay")
    assert created is False and again.id == payment.id
    assert _snapshot(again) == ORIGINAL
    assert Payment.objects.count() == 1
    assert [c["account"] for c in STATE.ops("create")] == [host.SHOP_B]


def test_a_replay_of_an_unanswered_intent_keeps_its_snapshot(setup, events):
    """A renamed merchant is still the same desk: the intent is re-submitted."""
    STATE.fail_next = ["transport"]
    with pytest.raises(payments.PaymentError):
        _create(key="k-int")
    _reconfigure(setup)
    again, created = _create(key="k-int")
    assert created is False and again.provider_ref and not again.needs_review
    assert _snapshot(again) == ORIGINAL


def _persist_mismatch(payment):
    """The current mismatch episode began longer ago than the grace period."""
    Payment.objects.filter(pk=payment.pk).update(
        desk_changed_at=timezone.now() - timedelta(seconds=3601), last_error="desk_changed",
        next_check_at=timezone.now() - timedelta(seconds=1))


def _due(payment):
    Payment.objects.filter(pk=payment.pk).update(next_check_at=timezone.now() - timedelta(seconds=1))


def test_a_desk_change_holds_an_intent_back_until_the_desk_matches(setup, events):
    STATE.fail_next = ["transport"]
    with pytest.raises(payments.PaymentError):
        _create(key="k-int")
    _replace_desk(setup)
    again, created = _create(key="k-int")
    row = Payment.objects.get(pk=again.pk)
    assert created is False and len(STATE.ops("create")) == 1
    # A condition, not a parked state: soft marker, still in the polling set.
    assert (row.status, row.provider_ref, row.needs_review, row.last_error) == (
        "created", "", False, "desk_changed")
    assert row.next_check_at is not None and row.desk_changed_at is not None
    _due(row)
    assert payments.poll_payments()["desk_changed"] == 1
    assert len(STATE.ops("create")) == 1 and _ref_events(events) == []

    # Persisted past the grace period: one fact for a person, still polled.
    _persist_mismatch(row)
    payments.poll_payments()
    _persist_mismatch(row)
    payments.poll_payments()
    row.refresh_from_db()
    assert (row.needs_review, row.review_reason) == (True, "desk_changed")
    assert row.next_check_at is not None
    assert row.status_changes.filter(reason="desk_changed").count() == 1
    assert [(n, p["review_reason"], p["desk_ref"]) for n, p in _ref_events(events)] == [
        ("payment.needs_review", "desk_changed", DESK_1)]

    # The desk matches again: the next poll re-submits by itself.
    _merchants(setup, desk_ref=DESK_1, recipient_name="Recipient B")
    _due(row)
    payments.poll_payments()
    row.refresh_from_db()
    assert row.status == "pending" and row.provider_ref and row.desk_changed_at is None
    assert len(STATE.ops("create")) == 2 and row.last_error == ""
    assert _snapshot(row) == ORIGINAL


def test_a_desk_ref_on_one_side_only_does_not_strand_an_intent(setup):
    _merchants(setup, desk_ref="")
    STATE.fail_next = ["transport"]
    with pytest.raises(payments.PaymentError):
        _create(key="k-new-desk")
    _merchants(setup, desk_ref=DESK_2)           # the host starts naming desks
    again, _ = _create(key="k-new-desk")
    assert again.status == "pending" and len(STATE.ops("create")) == 2


@pytest.mark.parametrize("desk_after", [DESK_1, ""], ids=["same_desk", "no_desk"])
def test_another_account_is_never_used_for_a_resubmit(setup, desk_after):
    STATE.fail_next = ["transport"]
    with pytest.raises(payments.PaymentError):
        _create(key="k-acct")
    _merchants(setup, desk_ref=desk_after, account_id=OTHER_SHOP, secret=OTHER_SECRET)
    again, _ = _create(key="k-acct")
    assert [c["account"] for c in STATE.ops("create")] == [host.SHOP_B]
    assert Payment.objects.get(pk=again.pk).last_error == "desk_changed"


def test_fetch_does_not_change_the_snapshot(setup):
    payment, _ = _create()
    _reconfigure(setup)
    STATE.set_status(payment.provider_ref, "succeeded")
    assert payments.refresh_payment(Payment.objects.get(pk=payment.pk)) == "applied"
    assert Payment.objects.get(pk=payment.pk).status == "succeeded"
    assert _snapshot(payment) == ORIGINAL


def test_a_callback_does_not_change_the_snapshot(setup):
    payment, _ = _create()
    _reconfigure(setup)
    STATE.set_status(payment.provider_ref, "succeeded")
    assert _callback(payment.provider_ref) == (200, "applied")
    assert _snapshot(payment) == ORIGINAL


def test_a_refund_does_not_change_the_snapshot(setup, events):
    payment, _ = _create()
    STATE.set_status(payment.provider_ref, "succeeded")
    _callback(payment.provider_ref)
    _reconfigure(setup)
    refund = payments.refund_payment(payment.id, idempotency_key="r-1", amount_minor=100000)
    assert refund.status == "succeeded"
    assert _snapshot(payment) == ORIGINAL
    refunded = [p for n, p in _ref_events(events) if n == "payment.refunded"]
    assert [(p["recipient_name"], p["desk_ref"]) for p in refunded] == [("Recipient B", DESK_1)]


def _paid(key="k-paid"):
    payment, _ = _create(key=key)
    STATE.set_status(payment.provider_ref, "succeeded")
    _callback(payment.provider_ref)
    return Payment.objects.get(pk=payment.pk)


def _refund_refused(payment, key):
    with pytest.raises(payments.PaymentError) as refused:
        payments.refund_payment(payment.id, idempotency_key=key, amount_minor=1000)
    return refused.value.status, refused.value.key, refused.value.data


def test_a_refund_through_a_replaced_desk_is_refused_until_the_desk_matches(setup, events):
    from stapel_billing.models import PaymentRefund

    payment = _paid()
    _replace_desk(setup)
    refused = (409, "error.409.payments_unavailable", {"reason": "desk_changed"})
    assert _refund_refused(payment, "r-1") == refused
    assert STATE.ops("refund") == [] and PaymentRefund.objects.count() == 0
    row = Payment.objects.get(pk=payment.pk)
    assert (row.needs_review, row.desk_changed_at) == (False, None)
    _merchants(setup, desk_ref=DESK_1)
    assert payments.refund_payment(payment.id, idempotency_key="r-1", amount_minor=1000).status == "succeeded"
    assert len(STATE.ops("refund")) == 1
    assert [n for n, _ in _ref_events(events) if n == "payment.needs_review"] == []


def test_a_pending_refund_is_measured_again_once_the_desk_matches(setup, events):
    payment = _paid()
    STATE.refund_status = "pending"
    refund = payments.refund_payment(payment.id, idempotency_key="r-p", amount_minor=1000)
    assert refund.status == "pending" and refund.provider_ref
    _replace_desk(setup)
    STATE.set_refund(refund.provider_ref, "succeeded")
    notice = STATE.refund_notification(refund.provider_ref)
    answer = payments.handle_callback("fake", body=notice, headers={SIGNATURE_HEADER: SIGNATURE_OK},
                                      source_ip="192.0.2.10")
    assert answer == (503, "error")               # the provider asks again later
    refund.refresh_from_db()
    assert payments.refresh_refund(refund) == "desk_changed"
    assert STATE.ops("fetch_refund") == []
    refund.refresh_from_db()
    assert (refund.status, refund.last_error) == ("pending", "desk_changed")
    _merchants(setup, desk_ref=DESK_1)
    STATE.set_refund(refund.provider_ref, "pending")
    assert payments.refresh_refund(refund) == "pending"
    refund.refresh_from_db()
    assert refund.last_error == ""
    STATE.set_refund(refund.provider_ref, "succeeded")
    assert payments.refresh_refund(refund) == "applied"
    refund.refresh_from_db()
    assert (refund.status, refund.last_error) == ("succeeded", "")
    assert Payment.objects.get(pk=payment.pk).refunded_minor == 1000
    assert [n for n, _ in _ref_events(events) if n.startswith("payment.refund")] == ["payment.refunded"]


def test_an_unanswered_refund_is_not_resent_through_a_replaced_desk(setup):
    payment = _paid()
    STATE.fail_next = ["transport"]
    with pytest.raises(payments.PaymentError):
        payments.refund_payment(payment.id, idempotency_key="r-lost", amount_minor=1000)
    _replace_desk(setup)
    assert _refund_refused(payment, "r-lost") == (
        409, "error.409.payments_unavailable", {"reason": "desk_changed"})
    assert len(STATE.ops("refund")) == 1
    _merchants(setup, desk_ref=DESK_1)
    assert payments.refund_payment(payment.id, idempotency_key="r-lost",
                                   amount_minor=1000).status == "succeeded"


def test_a_flagged_intent_still_expires_and_its_late_object_is_tracked(setup, events):
    STATE.fail_next = ["lost"]
    with pytest.raises(payments.PaymentError):
        _create(key="k-flag-exp")
    _replace_desk(setup, account_id=OTHER_SHOP, secret=OTHER_SECRET)
    row = Payment.objects.get()
    _persist_mismatch(row)
    payments.poll_payments()
    row.refresh_from_db()
    assert (row.needs_review, row.review_reason) == (True, "desk_changed")
    # The bound applies as usual: expiring asks nobody.
    Payment.objects.filter(pk=row.pk).update(
        created_at=timezone.now() - payments.RESUBMIT_WINDOW - timedelta(minutes=1),
        next_check_at=timezone.now() - timedelta(seconds=1))
    payments.poll_payments()
    row.refresh_from_db()
    assert (row.status, row.status_reason) == ("expired", "provider_unconfirmed")
    # Desk 1 back; its object turns up: recorded as late_submit and polled.
    _merchants(setup, desk_ref=DESK_1, account_id=host.SHOP_B, secret=host.SECRET_B)
    (ref,) = STATE.objects
    assert _callback(ref, payment_id=str(row.pk)) == (200, "review")
    row.refresh_from_db()
    assert row.status_changes.filter(reason="late_submit").count() == 1
    assert row.next_check_at is not None and len(STATE.ops("create")) == 1


def test_a_refund_without_a_desk_on_one_side_goes_through(setup):
    _merchants(setup, desk_ref="")
    payment = _paid()
    _merchants(setup, desk_ref=DESK_2)
    assert payments.refund_payment(payment.id, idempotency_key="r-n", amount_minor=1000).status == "succeeded"


def test_the_model_refuses_to_change_the_snapshot(setup):
    payment, _ = _create()
    row = Payment.objects.get(pk=payment.pk)
    row.desk_ref = DESK_2
    with pytest.raises(billing_models.FrozenFieldError):
        row.save()
    row = Payment.objects.get(pk=payment.pk)
    row.recipient_name = "Someone else"
    with pytest.raises(billing_models.FrozenFieldError):
        row.save(update_fields=["recipient_name", "updated_at"])
    # A save that does not write the snapshot goes through.
    row.settlement_reason = "checked"
    row.save(update_fields=["settlement_reason", "updated_at"])
    deferred = Payment.objects.only("id", "status").get(pk=payment.pk)
    deferred.desk_ref = DESK_2
    with pytest.raises(billing_models.FrozenFieldError):
        deferred.save()
    with pytest.raises(billing_models.FrozenFieldError):
        Payment.objects.filter(pk=payment.pk).update(desk_ref=DESK_2)
    with pytest.raises(billing_models.FrozenFieldError):
        Payment.objects.bulk_update([row], ["recipient_name"])
    upsert = Payment.objects.get(pk=payment.pk)
    upsert.desk_ref = DESK_2
    with pytest.raises(billing_models.FrozenFieldError):
        Payment.objects.bulk_create([upsert], update_conflicts=True, unique_fields=["id"],
                                    update_fields=["desk_ref"])
    assert _snapshot(payment) == ORIGINAL


# ─── The live merchant, not the snapshot, before a payment exists ────


def test_options_and_quote_read_the_live_recipient(setup):
    payment, _ = _create()
    _reconfigure(setup)
    from django.contrib.auth import get_user_model

    client = APIClient()
    client.force_authenticate(get_user_model().objects.create_user(username="p", password="pw"))
    options = client.get(f"{BASE}/options", {"scope_key": host.SCOPE_B}).json()
    quote = client.post(f"{BASE}/quote", {"items": [
        {"reference_type": host.REFERENCE_TYPE, "reference_key": "inv-b"}]}, format="json").json()
    assert options["recipient_name"] == quote["recipient_name"] == "Renamed Recipient"
    assert "desk_ref" not in options and "desk_ref" not in quote
    assert _snapshot(payment) == ORIGINAL


# ─── Facts ────────────────────────────────────────────────────────────


def test_every_reference_fact_carries_the_snapshot_from_the_row(setup, events):
    completed, _ = _create(key="k-ok")
    STATE.set_status(completed.provider_ref, "succeeded")
    _reconfigure(setup)                          # facts read the row, not the merchant
    _callback(completed.provider_ref)
    payments.refund_payment(completed.id, idempotency_key="r-1", amount_minor=1000)
    failed, _ = _create(key="k-fail", payer="u-2", ref="inv-c")
    STATE.set_status(failed.provider_ref, "failed")
    _callback(failed.provider_ref)
    review, _ = _create(key="k-rev", payer="u-3", ref="inv-d")
    STATE.set_status(review.provider_ref, "succeeded", amount_minor=1)
    _callback(review.provider_ref)

    seen = {}
    for name, payload in _ref_events(events):
        seen.setdefault(name, []).append((payload["recipient_name"], payload["desk_ref"]))
    assert seen == {
        "payment.completed": [("Recipient B", DESK_1)],
        "payment.refunded": [("Recipient B", DESK_1)],
        "payment.failed": [("Renamed Recipient", DESK_1)],
        "payment.needs_review": [("Renamed Recipient", DESK_1)],
    }


def test_a_row_without_a_snapshot_reads_as_not_recorded(setup, events):
    row = Payment.objects.create(
        payer_id="u-old", scope_key=host.SCOPE_B, provider="fake", merchant_account_id=host.SHOP_B,
        method="sbp", currency="RUB", amount_minor=450000, idempotency_key="old",
        request_fingerprint="x",
    )
    assert (row.recipient_name, row.desk_ref) == ("", "")
    dto = payment_to_dto(row)
    assert (dto.recipient_name, dto.desk_ref) == ("", "")
    assert payments._payload(row)["recipient_name"] == ""


# ─── Desks ───────────────────────────────────────────────────────────


def test_the_merchant_desk_ref_is_validated():
    assert merchant_from_mapping({"provider": "fake", "desk_ref": DESK_1}).desk_ref == DESK_1
    assert merchant_from_mapping({"provider": "fake"}).desk_ref == ""
    for bad in (42, "x" * 65, ["desk"]):
        with pytest.raises(ValueError):
            merchant_from_mapping({"provider": "fake", "desk_ref": bad})
    with pytest.raises(ValueError):
        Merchant(provider="fake", desk_ref="x" * 65)
    with pytest.raises(ValueError):
        Merchant(provider="fake", secret=OTHER_SECRET, desk_ref=OTHER_SECRET)


def test_a_desk_ref_never_contains_the_secret_nor_the_reverse():
    secret = "s3cr3t-value"
    for desk_ref in ("x-" + secret, secret + "-1", secret[1:10]):
        with pytest.raises(ValueError):
            Merchant(provider="fake", secret=secret, desk_ref=desk_ref)
    # Below SECRET_OVERLAP_MIN_LENGTH a coincidence is not a leak.
    assert Merchant(provider="fake", secret="abc", desk_ref="desk-abc-1").desk_ref == "desk-abc-1"
    assert Merchant(provider="fake", secret=secret, desk_ref="cr3t").desk_ref == "cr3t"


@pytest.mark.parametrize("bad", [12345, "x" * 65, "Recipient-" + host.SECRET_B],
                         ids=["not_a_string", "too_long", "contains_the_secret"])
def test_an_invalid_resolver_answer_is_an_unavailable_merchant(setup, caplog, bad):
    payment, _ = _create()
    _merchants(setup, desk_ref=bad)
    STATE.set_status(payment.provider_ref, "succeeded")
    caplog.set_level(logging.ERROR)
    assert _callback(payment.provider_ref) == (503, "error")
    # The payment recorded its desk: no usable merchant is the desk condition.
    assert payments.refresh_payment(Payment.objects.get(pk=payment.pk)) == "desk_changed"
    assert Payment.objects.get(pk=payment.pk).last_error == "desk_changed"
    with pytest.raises(payments.PaymentError) as refused:
        _create(key="k-other")
    assert refused.value.status == 409
    assert Payment.objects.get(pk=payment.pk).status == "pending"
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "invalid merchant for scope" in text
    assert str(bad) not in text and host.SECRET_B not in text


def test_a_bad_desk_ref_in_merchants_fails_the_boot_check(setup):
    from stapel_billing.checks import check_reference_payments

    _merchants(setup, desk_ref="x" * 65)
    ids = [f.id for f in check_reference_payments(None) if f.level >= checks.ERROR]
    assert "stapel_billing.E109" in ids


_DESKS = {}
RESOLVER_MODULE = "stapel_billing.tests.test_payment_recipient_snapshot"


def two_desk_resolver(scope_key):
    """A host with two desks in one scope, choosing one itself."""
    return _DESKS.get("current")


def _desks():
    # The resolver is imported by its dotted path, which may be another
    # module object than the one pytest collected.
    import importlib

    return importlib.import_module(RESOLVER_MODULE)._DESKS


def test_two_desks_in_one_scope_never_settle_each_others_payments(setup):
    conf = dict(setup.STAPEL_BILLING)
    conf["MERCHANT_RESOLVER"] = f"{RESOLVER_MODULE}.two_desk_resolver"
    setup.STAPEL_BILLING = conf
    desk_a = Merchant(provider="fake", account_id=host.SHOP_B, secret=host.SECRET_B,
                      methods=("sbp",), recipient_name="Recipient B", desk_ref=DESK_1)
    desk_b = Merchant(provider="fake", account_id=OTHER_SHOP, secret=OTHER_SECRET,
                      methods=("sbp",), recipient_name="Recipient B", desk_ref=DESK_2)
    desks = _desks()
    desks["current"] = desk_a
    pay_a, _ = _create(key="k-a")
    desks["current"] = desk_b
    pay_b, _ = _create(key="k-b", payer="u-2", ref="inv-c")
    assert (Payment.objects.get(pk=pay_a.pk).desk_ref, Payment.objects.get(pk=pay_b.pk).desk_ref) == (DESK_1, DESK_2)

    # Desk B's object, claiming to be A's payment, settles B or nothing.
    STATE.set_status(pay_b.provider_ref, "succeeded")
    _callback(pay_b.provider_ref, payment_id=str(pay_a.id))
    assert Payment.objects.get(pk=pay_a.pk).status == "pending"
    # A's object measured as held by desk B's account: review, not success.
    outcome = payments.apply_snapshot(pay_a.id, ProviderPayment(
        provider_ref=pay_a.provider_ref, status="succeeded", provider_status="succeeded",
        amount_minor=450000, currency="RUB", account_id=OTHER_SHOP,
        payment_id=str(pay_a.id)), source=payments.SOURCE_CALLBACK)
    pay_a = Payment.objects.get(pk=pay_a.pk)
    assert outcome == "review" and pay_a.review_reason == "recipient_mismatch"
    desks.clear()


def test_a_lost_answer_then_another_account_opens_no_second_provider_payment(setup, events):
    """Desk 1 created the object, its answer was lost; the scope now has a
    desk at another account. The replay asks nobody, desk 1's callback is
    not fetched with desk 2's credentials and is asked again later (503),
    and no fact names a false desk."""
    STATE.fail_next = ["lost"]
    with pytest.raises(payments.PaymentError):
        _create(key="k-6a")
    _replace_desk(setup, account_id=OTHER_SHOP, secret=OTHER_SECRET)
    again, _ = _create(key="k-6a")
    assert sorted(o["account_id"] for o in STATE.objects.values()) == [host.SHOP_B]
    (desk_1_object,) = STATE.objects
    STATE.set_status(desk_1_object, "succeeded")
    assert _callback(desk_1_object, payment_id=str(again.pk)) == (503, "error")
    assert STATE.ops("fetch") == []
    row = Payment.objects.get(pk=again.pk)
    assert (row.status, row.last_error) == ("created", "desk_changed")
    assert _ref_events(events) == []
    # The host puts desk 1 back: its retried callback is measured and lands once.
    _merchants(setup, desk_ref=DESK_1, account_id=host.SHOP_B, secret=host.SECRET_B)
    assert _callback(desk_1_object, payment_id=str(again.pk)) == (200, "applied")
    assert _callback(desk_1_object, payment_id=str(again.pk)) == (200, "duplicate")
    assert [(n, p["desk_ref"]) for n, p in _ref_events(events)] == [("payment.completed", DESK_1)]


def test_another_desk_at_the_same_account_is_not_used_for_a_resubmit(setup, events):
    """Two desks (credentials) on one provider account: the account check
    alone cannot see it, the desk does."""
    STATE.fail_next = ["transport"]
    with pytest.raises(payments.PaymentError):
        _create(key="k-6b")
    _merchants(setup, desk_ref=DESK_2, secret=OTHER_SECRET)
    again, _ = _create(key="k-6b")
    assert [c["secret"] == OTHER_SECRET for c in STATE.ops("create")] == [False]
    row = Payment.objects.get(pk=again.pk)
    assert (row.status, row.last_error) == ("created", "desk_changed")
    assert "payment.completed" not in [n for n, _ in _ref_events(events)]


@pytest.mark.parametrize("credentials", ["same", "other"])
def test_a_paid_payment_behind_a_renamed_desk_is_recorded_once_the_desk_matches(
        setup, events, credentials):
    payment, _ = _create()
    if credentials == "same":
        _replace_desk(setup)                     # only the desk id rotated
    else:
        _replace_desk(setup, account_id=OTHER_SHOP, secret=OTHER_SECRET)
    STATE.set_status(payment.provider_ref, "succeeded")
    assert _callback(payment.provider_ref) == (503, "error")
    assert payments.refresh_payment(Payment.objects.get(pk=payment.pk)) == "desk_changed"
    assert STATE.ops("fetch") == []
    row = Payment.objects.get(pk=payment.pk)
    assert (row.status, row.needs_review, row.last_error, row.desk_ref) == (
        "pending", False, "desk_changed", DESK_1)
    assert row.next_check_at is not None and _ref_events(events) == []
    _merchants(setup, desk_ref=DESK_1, account_id=host.SHOP_B, secret=host.SECRET_B)
    _due(row)
    payments.poll_payments()
    row.refresh_from_db()
    assert (row.status, row.desk_changed_at, row.last_error) == ("succeeded", None, "")
    assert [n for n, _ in _ref_events(events)] == ["payment.completed"]


def test_a_payment_without_a_desk_is_still_fetched_by_the_account(setup):
    """Known limit: with no desk on one side, only the measured account is
    compared (``recipient_mismatch``)."""
    _merchants(setup, desk_ref="")
    payment, _ = _create()
    _merchants(setup, desk_ref=DESK_2)
    STATE.set_status(payment.provider_ref, "succeeded")
    assert _callback(payment.provider_ref) == (200, "applied")


# ─── No secret anywhere ───────────────────────────────────────────────


def test_no_secret_in_row_response_fact_or_log(setup, events, caplog):
    caplog.set_level(logging.DEBUG)
    payment, _ = _create()
    STATE.set_status(payment.provider_ref, "succeeded")
    _callback(payment.provider_ref)
    row = Payment.objects.filter(pk=payment.pk).values().get()
    from django.contrib.auth import get_user_model

    user = get_user_model().objects.create_user(username="staff", password="pw", is_staff=True)
    client = APIClient()
    client.force_authenticate(user)
    body = client.get(f"{BASE}/{payment.id}").content.decode()
    dumped = json.dumps([row, body, _ref_events(events)], default=str)
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert DESK_1 in dumped
    for secret in (host.SECRET_A, host.SECRET_B):
        assert secret not in dumped and secret not in text
    assert host.SECRET_B not in repr(Merchant(provider="fake", secret=host.SECRET_B, desk_ref=DESK_1))


# ─── A mismatch is bounded by the horizons ───────────────────────────


def _conf(settings, **values):
    conf = dict(settings.STAPEL_BILLING)
    conf.update(values)
    settings.STAPEL_BILLING = conf


def _ago(**delta):
    return timezone.now() - timedelta(**delta)


def _needs_review_reasons(seen):
    return [p["review_reason"] for n, p in _ref_events(seen) if n == "payment.needs_review"]


def _poll_at_age(payment, **age):
    """The beat at *age* after creation: the row is due and polled."""
    Payment.objects.filter(pk=payment.pk).update(created_at=_ago(**age),
                                                 next_check_at=_ago(seconds=1))
    return payments.poll_payments()


def test_a_mismatch_ending_inside_the_horizon_resumes_at_the_next_check(setup, events):
    _conf(setup, PAYMENT_POLL_GIVE_UP_SECONDS=7200)
    payment, _ = _create(key="k-inside")
    _replace_desk(setup)
    STATE.set_status(payment.provider_ref, "succeeded")      # paid; callbacks lost
    _poll_at_age(payment, minutes=30)
    row = Payment.objects.get(pk=payment.pk)
    assert row.next_check_at is not None and row.last_error == "desk_changed"
    assert STATE.ops("fetch") == []
    _merchants(setup, desk_ref=DESK_1, recipient_name="Recipient B")
    _poll_at_age(payment, minutes=90)
    row.refresh_from_db()
    assert (row.status, row.needs_review, row.desk_changed_at) == ("succeeded", False, None)
    assert [n for n, _ in _ref_events(events)] == ["payment.completed"]


def test_an_open_payment_mismatched_at_the_horizon_is_desk_unreachable(setup, events):
    _conf(setup, PAYMENT_POLL_GIVE_UP_SECONDS=7200)
    payment, _ = _create(key="k-unreach")
    _replace_desk(setup)
    STATE.set_status(payment.provider_ref, "succeeded")
    for hours in (1, 3):
        _poll_at_age(payment, hours=hours)
    row = Payment.objects.get(pk=payment.pk)
    assert row.status == "pending"
    assert row.poll_tail_at is not None and row.next_check_at is not None   # slowed, not stopped
    assert payments.refresh_payment(row) == "desk_changed"          # still mismatched: no repeat
    assert (row.needs_review, row.review_reason) == (True, "desk_unreachable")
    assert row.status_changes.filter(reason="desk_unreachable").count() == 1
    assert _needs_review_reasons(events) == ["desk_unreachable"]
    assert STATE.ops("fetch") == []
    # A person restores the desk and asks again: measured through the desk,
    # the uncertainty ends and the clean success is a plain completion.
    _merchants(setup, desk_ref=DESK_1, recipient_name="Recipient B")
    assert payments.refresh_payment(Payment.objects.get(pk=row.pk)) == "applied"
    row.refresh_from_db()
    assert (row.status, row.needs_review, row.review_reason) == ("succeeded", False, "")
    assert row.status_changes.filter(reason="desk_measured").count() == 1
    completed = [p for n, p in _ref_events(events) if n == "payment.completed"]
    assert len(completed) == 1 and "review_reason" not in completed[0]
    assert "needs_review" not in completed[0]


@pytest.mark.parametrize("grace", [3600, 86400])
def test_an_intent_expiring_under_a_mismatch_is_desk_unreachable(setup, events, grace):
    _conf(setup, PAYMENT_DESK_CHANGE_GRACE_SECONDS=grace)
    STATE.fail_next = ["lost"]
    with pytest.raises(payments.PaymentError):
        _create(key="k-int-unreach")
    row = Payment.objects.get()
    (ref,) = STATE.objects
    STATE.set_status(ref, "succeeded")                       # the payer paid
    _replace_desk(setup)
    _poll_at_age(row, minutes=10)
    _poll_at_age(row, hours=24)                               # past the bound
    row.refresh_from_db()
    assert (row.status, row.status_reason) == ("expired", "provider_unconfirmed")
    assert (row.needs_review, row.review_reason) == (True, "desk_unreachable")
    # The evidence stays with the row that owes the flag.
    assert row.desk_changed_at is not None and row.next_check_at is None
    assert [n for n, _ in _ref_events(events)][-2:] == ["payment.failed", "payment.needs_review"]
    assert _needs_review_reasons(events)[-1] == "desk_unreachable"
    assert len(STATE.ops("create")) == 1
    # Nothing billing holds names the provider object: a refresh cannot find it.
    _merchants(setup, desk_ref=DESK_1, recipient_name="Recipient B")
    assert payments.refresh_payment(Payment.objects.get(pk=row.pk)) == "duplicate"
    # The provider's own callback names our id: measured, it is a late
    # success like any other.
    assert _callback(ref, payment_id=str(row.pk)) == (200, "review")
    row.refresh_from_db()
    assert (row.status, row.review_reason) == ("succeeded", "late_success")
    assert _needs_review_reasons(events)[-1] == "late_success"
    assert "payment.completed" not in [n for n, _ in _ref_events(events)]


def test_a_resubmit_sent_after_the_match_ends_the_desk_evidence(setup, events):
    """The desk came back and a re-submit went out through it, unanswered:
    the expiry is the ordinary provider_unconfirmed one, not the desk's."""
    STATE.fail_next = ["transport"]
    with pytest.raises(payments.PaymentError):
        _create(key="k-int-after")
    row = Payment.objects.get()
    _replace_desk(setup)
    _poll_at_age(row, minutes=10)
    _merchants(setup, desk_ref=DESK_1, recipient_name="Recipient B")
    STATE.fail_next = ["transport"]
    _poll_at_age(row, minutes=20)
    row.refresh_from_db()
    assert (row.status, row.last_error) == ("created", "fake create: connection reset")
    assert row.desk_changed_at is None
    _poll_at_age(row, hours=24)
    row.refresh_from_db()
    assert (row.status, row.needs_review, row.review_reason) == ("expired", False, "")
    assert _needs_review_reasons(events) == []


def test_a_flap_that_held_back_no_resubmit_leaves_no_trace(setup, events):
    STATE.fail_next = ["transport"]
    with pytest.raises(payments.PaymentError):
        _create(key="k-int-flap")
    row = Payment.objects.get()
    Payment.objects.filter(pk=row.pk).update(next_check_at=timezone.now() + timedelta(minutes=5))
    _replace_desk(setup)
    assert payments.refresh_payment(Payment.objects.get(pk=row.pk)) == "desk_changed"
    row.refresh_from_db()
    assert (row.desk_changed_at, row.last_error) == (None, "fake create: connection reset")
    _merchants(setup, desk_ref=DESK_1, recipient_name="Recipient B")
    STATE.fail_next = ["transport"] * 100
    _poll_at_age(row, hours=24)
    row.refresh_from_db()
    assert (row.status, row.needs_review) == ("expired", False)


def test_an_answered_submit_after_the_match_ends_the_evidence(setup, events):
    STATE.fail_next = ["transport"]
    with pytest.raises(payments.PaymentError):
        _create(key="k-int-ok")
    row = Payment.objects.get()
    _replace_desk(setup)
    _poll_at_age(row, minutes=10)
    _merchants(setup, desk_ref=DESK_1, recipient_name="Recipient B")
    _poll_at_age(row, minutes=20)
    row.refresh_from_db()
    assert (row.status, row.desk_changed_at, row.needs_review) == ("pending", None, False)


def test_a_payer_replay_right_after_the_match_submits_at_once(setup):
    STATE.fail_next = ["transport"]
    with pytest.raises(payments.PaymentError):
        _create(key="k-prompt")
    _replace_desk(setup)
    again, _ = _create(key="k-prompt")                       # during the mismatch
    row = Payment.objects.get(pk=again.pk)
    assert row.next_check_at > timezone.now() and row.last_error == "desk_changed"
    _merchants(setup, desk_ref=DESK_1, recipient_name="Recipient B")
    again, _ = _create(key="k-prompt")                       # right after the fix
    assert again.status == "pending" and len(STATE.ops("create")) == 2
    assert again.last_error == ""


def test_a_refresh_right_after_the_match_submits_at_once(setup):
    STATE.fail_next = ["transport"]
    with pytest.raises(payments.PaymentError):
        _create(key="k-prompt-r")
    row = Payment.objects.get()
    _replace_desk(setup)
    _due(row)
    assert payments.refresh_payment(Payment.objects.get(pk=row.pk)) == "desk_changed"
    _merchants(setup, desk_ref=DESK_1, recipient_name="Recipient B")
    assert payments.refresh_payment(Payment.objects.get(pk=row.pk)) == "submitted"


def test_a_late_row_under_a_mismatch_is_polled_to_its_horizon(setup, events):
    _conf(setup, PAYMENT_POLL_GIVE_UP_SECONDS=3600)
    STATE.fail_next = ["lost"]
    with pytest.raises(payments.PaymentError):
        _create(key="k-late-desk")
    row = Payment.objects.get()
    _poll_at_age(row, hours=2)                                # expires at the bound
    (ref,) = STATE.objects
    assert _callback(ref, payment_id=str(row.pk)) == (200, "review")   # late_submit
    _replace_desk(setup)
    _due(row)
    payments.poll_payments()
    row.refresh_from_db()
    assert row.next_check_at is not None and row.last_error == "desk_changed"
    row.status_changes.filter(reason="late_submit").update(created_at=_ago(hours=2))
    _due(row)
    payments.poll_payments()
    row.refresh_from_db()
    assert row.poll_tail_at is not None and row.next_check_at is not None
    assert row.last_error == "desk_changed"
    assert row.review_reason == "desk_unreachable"
    assert _needs_review_reasons(events)[-1] == "desk_unreachable"


# ─── Refunds under a mismatch ─────────────────────────────────────────


def _pending_refund(payment, key="r-long"):
    STATE.refund_status = "pending"
    refund = payments.refund_payment(payment.id, idempotency_key=key, amount_minor=1000)
    assert refund.status == "pending" and refund.provider_ref
    return refund


def _lost_refund(payment, key="r-lost-answer"):
    STATE.refund_status = "pending"
    STATE.fail_next = ["transport"]
    with pytest.raises(payments.PaymentError):
        payments.refund_payment(payment.id, idempotency_key=key, amount_minor=1000)
    return PaymentRefund.objects.get(idempotency_key=key)


def test_a_pending_refund_mismatched_at_the_horizon_is_desk_unreachable(setup, events):
    _conf(setup, PAYMENT_POLL_GIVE_UP_SECONDS=7200, PAYMENT_POLL_TAIL_SECONDS=0)
    payment = _paid()
    refund = _pending_refund(payment)
    _replace_desk(setup)
    STATE.set_refund(refund.provider_ref, "succeeded")
    PaymentRefund.objects.filter(pk=refund.pk).update(created_at=_ago(hours=1),
                                                      updated_at=_ago(hours=1))
    payments.poll_payments()
    refund.refresh_from_db()
    assert refund.last_error == "desk_changed"
    PaymentRefund.objects.filter(pk=refund.pk).update(created_at=_ago(hours=3),
                                                      updated_at=_ago(hours=1),
                                                      next_check_at=_ago(seconds=1))
    payments.poll_payments()
    refund.refresh_from_db()
    assert (refund.status, refund.next_check_at) == ("pending", None)
    assert refund.poll_gave_up_at is not None
    row = Payment.objects.get(pk=payment.pk)
    assert (row.needs_review, row.review_reason) == (True, "desk_unreachable")
    assert _needs_review_reasons(events) == ["desk_unreachable", "poll_gave_up"]
    assert STATE.ops("fetch_refund") == []


def test_a_refund_stopped_past_the_horizon_without_a_mismatch_is_not_desk_unreachable(setup, events):
    _conf(setup, PAYMENT_POLL_GIVE_UP_SECONDS=7200, PAYMENT_POLL_TAIL_SECONDS=0)
    payment = _paid()
    refund = _pending_refund(payment)
    PaymentRefund.objects.filter(pk=refund.pk).update(created_at=_ago(hours=3),
                                                      updated_at=_ago(hours=1))
    payments.poll_payments()
    refund.refresh_from_db()
    assert refund.poll_gave_up_at is not None and refund.next_check_at is None
    assert Payment.objects.get(pk=payment.pk).review_reason == "poll_gave_up"
    assert _needs_review_reasons(events) == ["poll_gave_up"]


def test_a_refund_first_seen_mismatched_past_its_horizon_is_desk_unreachable(setup, events):
    _conf(setup, PAYMENT_POLL_GIVE_UP_SECONDS=7200, PAYMENT_POLL_TAIL_SECONDS=0)
    payment = _paid()
    refund = _pending_refund(payment)
    _replace_desk(setup)
    PaymentRefund.objects.filter(pk=refund.pk).update(created_at=_ago(hours=3),
                                                      updated_at=_ago(hours=1))
    payments.poll_payments()
    assert PaymentRefund.objects.get(pk=refund.pk).poll_gave_up_at is not None
    assert Payment.objects.get(pk=payment.pk).review_reason == "desk_unreachable"
    assert _needs_review_reasons(events) == ["desk_unreachable", "poll_gave_up"]


def test_an_unanswered_refund_whose_window_passed_without_a_mismatch_is_not_desk_unreachable(
        setup, events):
    payment = _paid()
    refund = _lost_refund(payment)
    PaymentRefund.objects.filter(pk=refund.pk).update(created_at=_ago(hours=24),
                                                      updated_at=_ago(hours=1))
    payments.poll_payments()
    assert PaymentRefund.objects.get(pk=refund.pk).poll_gave_up_at is not None
    assert Payment.objects.get(pk=payment.pk).review_reason == "poll_gave_up"
    assert _needs_review_reasons(events) == ["poll_gave_up"]


def test_an_unanswered_refund_whose_window_passed_under_a_mismatch_is_desk_unreachable(setup, events):
    payment = _paid()
    refund = _lost_refund(payment)
    _replace_desk(setup)
    PaymentRefund.objects.filter(pk=refund.pk).update(updated_at=_ago(hours=1))
    payments.poll_payments()
    refund.refresh_from_db()
    assert refund.last_error == "desk_changed"
    _merchants(setup, desk_ref=DESK_1)                        # back, but too late
    PaymentRefund.objects.filter(pk=refund.pk).update(created_at=_ago(hours=24),
                                                      updated_at=_ago(hours=1),
                                                      next_check_at=_ago(seconds=1))
    payments.poll_payments()
    refund.refresh_from_db()
    assert (refund.status, refund.next_check_at) == ("pending", None)
    assert refund.poll_gave_up_at is not None
    assert Payment.objects.get(pk=payment.pk).review_reason == "desk_unreachable"
    assert _needs_review_reasons(events) == ["desk_unreachable", "poll_gave_up"]
    assert len(STATE.ops("refund")) == 1


def test_a_refunds_marker_is_dropped_when_the_desk_matches(setup):
    payment = _paid()
    refund = _lost_refund(payment)
    _replace_desk(setup)
    PaymentRefund.objects.filter(pk=refund.pk).update(updated_at=_ago(hours=1))
    payments.poll_payments()
    _merchants(setup, desk_ref=DESK_1)
    STATE.fail_next = ["transport"]                           # the re-send does not answer
    with pytest.raises(payments.ProviderUnavailable):
        payments.refresh_refund(PaymentRefund.objects.get(pk=refund.pk))
    assert PaymentRefund.objects.get(pk=refund.pk).last_error == ""


# ─── A row in a final state under a mismatch ─────────────────────────


def test_a_settled_payment_is_not_touched_by_a_refresh_during_a_mismatch(setup, events):
    _conf(setup, PAYMENT_DESK_CHANGE_GRACE_SECONDS=0)
    payment = _paid()
    fetches = len(STATE.ops("fetch"))
    before = Payment.objects.filter(pk=payment.pk).values().get()
    _replace_desk(setup)
    assert payments.refresh_payment(Payment.objects.get(pk=payment.pk)) == "desk_changed"
    assert Payment.objects.filter(pk=payment.pk).values().get() == before
    assert [n for n, _ in _ref_events(events)] == ["payment.completed"]
    assert len(STATE.ops("fetch")) == fetches


def test_a_duplicate_callback_of_a_settled_payment_costs_one_deferred_fetch(setup, events):
    _conf(setup, PAYMENT_DESK_CHANGE_GRACE_SECONDS=0)
    payment = _paid()
    fetches = len(STATE.ops("fetch"))
    _replace_desk(setup)
    assert _callback(payment.provider_ref) == (503, "error")
    assert _callback(payment.provider_ref) == (503, "error")   # the provider's retry
    row = Payment.objects.get(pk=payment.pk)
    assert (row.status, row.needs_review, row.last_error) == ("succeeded", False, "desk_changed")
    assert row.next_check_at is not None and row.desk_changed_at is not None
    _due(row)
    payments.poll_payments()                                   # still mismatched
    assert len(STATE.ops("fetch")) == fetches
    _merchants(setup, desk_ref=DESK_1, recipient_name="Recipient B")
    _due(row)
    payments.poll_payments()
    row.refresh_from_db()
    assert (row.status, row.needs_review, row.last_error) == ("succeeded", False, "")
    assert (row.next_check_at, row.desk_changed_at) == (None, None)
    assert len(STATE.ops("fetch")) == fetches + 1
    assert [n for n, _ in _ref_events(events)] == ["payment.completed"]
    payments.poll_payments()
    assert len(STATE.ops("fetch")) == fetches + 1              # out of the poll set


def test_a_reversal_reported_during_a_mismatch_is_recorded_once_the_desk_matches(setup, events):
    payment = _paid()
    _replace_desk(setup)
    STATE.set_status(payment.provider_ref, "cancelled", reason="chargeback")
    assert _callback(payment.provider_ref) == (503, "error")   # retries run out
    _merchants(setup, desk_ref=DESK_1, recipient_name="Recipient B")
    _due(payment)
    payments.poll_payments()                                    # no callback retry
    row = Payment.objects.get(pk=payment.pk)
    assert (row.status, row.needs_review, row.review_reason) == (
        "succeeded", True, "status_after_success")
    assert _needs_review_reasons(events) == ["status_after_success"]
    assert row.next_check_at is None


def test_a_reported_change_unreadable_past_the_horizon_is_desk_unreachable(setup, events):
    _conf(setup, PAYMENT_POLL_GIVE_UP_SECONDS=7200)
    payment = _paid()
    Payment.objects.filter(pk=payment.pk).update(created_at=_ago(days=10))
    _replace_desk(setup)
    assert _callback(payment.provider_ref) == (503, "error")
    row = Payment.objects.get(pk=payment.pk)
    assert row.next_check_at is not None                         # counted from the callback
    Payment.objects.filter(pk=row.pk).update(desk_changed_at=_ago(hours=1),
                                             next_check_at=_ago(seconds=1))
    payments.poll_payments()
    assert Payment.objects.get(pk=row.pk).needs_review is False
    Payment.objects.filter(pk=row.pk).update(desk_changed_at=_ago(hours=3),
                                             next_check_at=_ago(seconds=1))
    payments.poll_payments()
    row.refresh_from_db()
    assert row.status == "succeeded"
    assert row.poll_tail_at is not None and row.next_check_at is not None   # slowed, not stopped
    assert row.desk_changed_at is not None                        # owes the flag
    assert (row.needs_review, row.review_reason) == (True, "desk_unreachable")
    assert _needs_review_reasons(events) == ["desk_unreachable"]
    # Restored, measured through its desk: the uncertainty ends.
    _merchants(setup, desk_ref=DESK_1, recipient_name="Recipient B")
    assert payments.refresh_payment(Payment.objects.get(pk=row.pk)) == "duplicate"
    row.refresh_from_db()
    assert (row.needs_review, row.review_reason) == (False, "")


def test_a_callback_naming_an_expired_intent_during_a_mismatch_is_desk_unreachable(setup, events):
    _conf(setup, PAYMENT_POLL_GIVE_UP_SECONDS=3600)
    STATE.fail_next = ["lost"]
    with pytest.raises(payments.PaymentError):
        _create(key="k-exp-cb")
    row = Payment.objects.get()
    _poll_at_age(row, hours=2)                                   # expires, no evidence
    row.refresh_from_db()
    assert (row.status, row.needs_review) == ("expired", False)
    (ref,) = STATE.objects
    STATE.set_status(ref, "succeeded")
    _replace_desk(setup)
    assert _callback(ref, payment_id=str(row.pk)) == (503, "error")
    row.refresh_from_db()
    assert (row.review_reason, row.provider_ref, row.next_check_at) == ("desk_unreachable", "", None)
    assert _needs_review_reasons(events) == ["desk_unreachable"]
    _merchants(setup, desk_ref=DESK_1, recipient_name="Recipient B")
    assert _callback(ref, payment_id=str(row.pk)) == (200, "review")   # the provider retries
    row.refresh_from_db()
    assert (row.status, row.review_reason) == ("succeeded", "late_success")


def test_a_late_row_measured_after_desk_unreachable_falls_back_to_its_late_reason(setup, events):
    _conf(setup, PAYMENT_POLL_GIVE_UP_SECONDS=3600)
    STATE.fail_next = ["lost"]
    with pytest.raises(payments.PaymentError):
        _create(key="k-late-back")
    row = Payment.objects.get()
    _poll_at_age(row, hours=2)
    (ref,) = STATE.objects
    assert _callback(ref, payment_id=str(row.pk)) == (200, "review")    # late_submit
    _replace_desk(setup)
    row.status_changes.filter(reason="late_submit").update(created_at=_ago(hours=2))
    _due(row)
    payments.poll_payments()
    row.refresh_from_db()
    assert row.review_reason == "desk_unreachable"
    _merchants(setup, desk_ref=DESK_1, recipient_name="Recipient B")
    assert payments.refresh_payment(Payment.objects.get(pk=row.pk)) == "duplicate"
    row.refresh_from_db()
    assert (row.status, row.needs_review, row.review_reason) == ("expired", True, "late_submit")


def test_a_finished_refund_callback_during_a_mismatch_is_a_duplicate(setup):
    payment = _paid()
    refund = _pending_refund(payment)
    STATE.set_refund(refund.provider_ref, "succeeded")
    assert payments.refresh_refund(PaymentRefund.objects.get(pk=refund.pk)) == "applied"
    before = PaymentRefund.objects.filter(pk=refund.pk).values().get()
    _replace_desk(setup)
    notice = STATE.refund_notification(refund.provider_ref)
    answer = payments.handle_callback("fake", body=notice, headers={SIGNATURE_HEADER: SIGNATURE_OK},
                                      source_ip="192.0.2.10")
    assert answer == (200, "duplicate")
    assert PaymentRefund.objects.filter(pk=refund.pk).values().get() == before


# ─── The poll under many waiting rows ─────────────────────────────────


def test_rows_waiting_on_a_retired_desk_do_not_starve_other_payments(setup, events):
    _conf(setup, PAYMENT_POLL_BATCH=2, PAYMENT_POLL_GIVE_UP_SECONDS=3600,
          PAYMENT_POLL_TAIL_SECONDS=0)
    for i in range(60):
        host.add_invoice(f"inv-r{i}", scope=host.SCOPE_B)
        payments.create_payment(
            payer_id=f"u-r{i}", method="sbp", idempotency_key=f"k-r{i}",
            items=[{"reference_type": host.REFERENCE_TYPE, "reference_key": f"inv-r{i}"}])
    Payment._base_manager.update(desk_ref="desk-retired", next_check_at=_ago(hours=5))
    for _ in range(3):        # 20 desk checks per run (10 x batch), none uses the batch
        payments.poll_payments()
    retired = Payment.objects.filter(desk_ref="desk-retired")
    assert retired.filter(last_error="desk_changed").count() == 60
    retired.update(next_check_at=_ago(hours=5))              # all overdue again
    STATE.fail_next = ["lost"]
    with pytest.raises(payments.PaymentError):
        _create(key="k-victim", payer="victim")
    victim = Payment.objects.get(idempotency_key="k-victim")
    ref = next(r for r, o in STATE.objects.items() if o["payment_id"] == str(victim.pk))
    STATE.set_status(ref, "succeeded")
    _due(victim)
    payments.poll_payments()          # waiting rows come after every other due row
    victim.refresh_from_db()
    assert victim.status == "succeeded"
    # Their horizon still ends them: polling stops, each is desk_unreachable.
    retired.update(created_at=_ago(hours=2), next_check_at=_ago(seconds=1))
    for _ in range(3):
        payments.poll_payments()
    assert retired.filter(next_check_at__isnull=True, review_reason="desk_unreachable",
                          poll_gave_up_at__isnull=False).count() == 60


def _live_payment(i):
    host.add_invoice(f"inv-l{i}", scope=host.SCOPE_B)
    return payments.create_payment(
        payer_id=f"u-l{i}", method="sbp", idempotency_key=f"k-l{i}",
        items=[{"reference_type": host.REFERENCE_TYPE, "reference_key": f"inv-l{i}"}])[0]


def test_rows_waiting_on_a_retired_desk_reach_their_horizon_under_load(setup, events):
    """More provider-asking rows than the batch are due on every run; the
    waiting rows are still compared every run and end at their horizon."""
    _conf(setup, PAYMENT_POLL_BATCH=2, PAYMENT_POLL_GIVE_UP_SECONDS=3600,
          PAYMENT_POLL_TAIL_SECONDS=0)
    waiting = [_live_payment(f"w{i}").pk for i in range(18)]     # within 10 x batch
    Payment._base_manager.filter(pk__in=waiting).update(desk_ref="desk-retired")
    live = [_live_payment(i).pk for i in range(10)]
    Payment._base_manager.filter(pk__in=live).update(desk_ref="")
    retired = Payment.objects.filter(pk__in=waiting)
    for minutes in (10, 30, 70):
        retired.update(created_at=_ago(minutes=minutes), next_check_at=_ago(hours=1))
        Payment.objects.filter(pk__in=live).update(next_check_at=_ago(seconds=1))
        report = payments.poll_payments()
        assert report["truncated"] is True                       # the batch is full
    assert retired.filter(next_check_at__isnull=True, review_reason="desk_unreachable",
                          poll_gave_up_at__isnull=False).count() == 18
    assert _needs_review_reasons(events).count("desk_unreachable") == 18
    assert _needs_review_reasons(events).count("poll_gave_up") == 18


def test_a_released_row_is_asked_in_the_same_run_only_when_the_batch_has_room(setup):
    _conf(setup, PAYMENT_POLL_BATCH=2)
    back = _live_payment("back")
    _replace_desk(setup)
    _due(back)
    payments.poll_payments()
    assert Payment.objects.get(pk=back.pk).last_error == "desk_changed"
    _merchants(setup, desk_ref=DESK_1, recipient_name="Recipient B")
    live = [_live_payment(i).pk for i in range(2)]
    Payment._base_manager.filter(pk__in=live).update(desk_ref="")
    Payment.objects.filter(pk__in=live + [back.pk]).update(next_check_at=_ago(seconds=1))
    fetches = len(STATE.ops("fetch"))
    payments.poll_payments()                                     # the batch goes to the live rows
    row = Payment.objects.get(pk=back.pk)
    assert (row.last_error, len(STATE.ops("fetch"))) == ("", fetches + 2)
    assert row.next_check_at <= timezone.now()                   # released: due
    payments.poll_payments()
    assert len(STATE.ops("fetch")) == fetches + 3
    _due(back)
    Payment.objects.filter(pk__in=live).update(next_check_at=timezone.now() + timedelta(hours=1))
    _replace_desk(setup)
    payments.poll_payments()
    _merchants(setup, desk_ref=DESK_1, recipient_name="Recipient B")
    _due(back)
    payments.poll_payments()                                     # room: asked at once
    assert len(STATE.ops("fetch")) == fetches + 4


def test_an_intent_released_but_not_sent_before_its_bound_is_desk_unreachable(setup, events):
    _conf(setup, PAYMENT_POLL_BATCH=1)
    STATE.fail_next = ["transport"]
    with pytest.raises(payments.PaymentError):
        _create(key="k-rel-int")
    intent = Payment.objects.get(idempotency_key="k-rel-int")
    _replace_desk(setup)
    _due(intent)
    payments.poll_payments()                                     # a re-submit held back
    _merchants(setup, desk_ref=DESK_1, recipient_name="Recipient B")
    other = _live_payment("busy")
    Payment._base_manager.filter(pk=other.pk).update(desk_ref="")
    Payment.objects.filter(pk__in=[intent.pk, other.pk]).update(next_check_at=_ago(seconds=1))
    creates = len(STATE.ops("create"))
    payments.poll_payments()                                     # released; the batch is full
    assert len(STATE.ops("create")) == creates
    Payment.objects.filter(pk=intent.pk).update(created_at=_ago(hours=24))
    Payment.objects.filter(pk=other.pk).update(next_check_at=None)
    payments.poll_payments()
    row = Payment.objects.get(pk=intent.pk)
    assert (row.status, row.review_reason) == ("expired", "desk_unreachable")


def _scheduled_final(setup):
    payment = _paid()
    _replace_desk(setup)
    assert _callback(payment.provider_ref) == (503, "error")
    _merchants(setup, desk_ref=DESK_1, recipient_name="Recipient B")
    return payment


def test_a_released_final_row_is_fetched_in_a_later_run(setup):
    _conf(setup, PAYMENT_POLL_BATCH=1)
    payment = _scheduled_final(setup)
    other = _live_payment("busy2")
    Payment._base_manager.filter(pk=other.pk).update(desk_ref="")
    Payment.objects.filter(pk=payment.pk).update(last_error="desk_changed")
    Payment.objects.filter(pk__in=[payment.pk, other.pk]).update(next_check_at=_ago(seconds=1))
    fetches = len(STATE.ops("fetch"))
    payments.poll_payments()                                     # the batch goes to the other row
    assert len(STATE.ops("fetch")) == fetches + 1
    payments.poll_payments()
    assert len(STATE.ops("fetch")) == fetches + 2
    assert Payment.objects.get(pk=payment.pk).next_check_at is None


def test_a_final_rows_failed_re_measurement_backs_off(setup):
    payment = _scheduled_final(setup)
    _due(payment)
    STATE.fail_next = ["transport"]
    payments.poll_payments()
    row = Payment.objects.get(pk=payment.pk)
    assert row.next_check_at > timezone.now() and row.desk_changed_at is not None
    _due(row)
    payments.poll_payments()
    row.refresh_from_db()
    assert (row.next_check_at, row.desk_changed_at) == (None, None)


# ─── Flags owed to refunds, missing merchants, episodes ─────────────


def test_a_refund_owed_flag_survives_a_payment_measurement_and_clears_with_the_refund(setup, events):
    _conf(setup, PAYMENT_POLL_GIVE_UP_SECONDS=7200, PAYMENT_POLL_TAIL_SECONDS=0)
    payment = _paid()
    refund = _pending_refund(payment)
    STATE.set_refund(refund.provider_ref, "succeeded")         # the money went back
    _replace_desk(setup)
    PaymentRefund.objects.filter(pk=refund.pk).update(created_at=_ago(hours=3),
                                                      updated_at=_ago(hours=1))
    payments.poll_payments()
    assert Payment.objects.get(pk=payment.pk).review_reason == "desk_unreachable"
    _merchants(setup, desk_ref=DESK_1, recipient_name="Recipient B")
    assert payments.refresh_payment(Payment.objects.get(pk=payment.pk)) == "duplicate"
    row = Payment.objects.get(pk=payment.pk)
    assert (row.needs_review, row.review_reason) == (True, "desk_unreachable")
    # The human path for the refund: refresh_refund through the restored desk.
    assert payments.refresh_refund(PaymentRefund.objects.get(pk=refund.pk)) == "applied"
    row.refresh_from_db()
    assert (row.needs_review, row.refunded_minor) == (False, 1000)
    assert row.status_changes.filter(reason="desk_measured").count() == 1
    refunded = [p for n, p in _ref_events(events) if n == "payment.refunded"]
    assert len(refunded) == 1 and "review_reason" not in refunded[0]


def test_a_refund_whose_create_answer_was_lost_keeps_the_flag(setup, events):
    payment = _paid()
    refund = _lost_refund(payment)
    _replace_desk(setup)
    PaymentRefund.objects.filter(pk=refund.pk).update(updated_at=_ago(hours=1))
    payments.poll_payments()
    PaymentRefund.objects.filter(pk=refund.pk).update(created_at=_ago(hours=24),
                                                      updated_at=_ago(hours=1),
                                                      next_check_at=_ago(seconds=1))
    _merchants(setup, desk_ref=DESK_1, recipient_name="Recipient B")
    payments.poll_payments()
    assert PaymentRefund.objects.get(pk=refund.pk).poll_gave_up_at is not None
    assert Payment.objects.get(pk=payment.pk).review_reason == "desk_unreachable"
    assert _needs_review_reasons(events) == ["desk_unreachable", "poll_gave_up"]
    assert payments.refresh_payment(Payment.objects.get(pk=payment.pk)) == "duplicate"
    # Nothing billing holds names the provider's refund: it stays flagged.
    assert payments.refresh_refund(PaymentRefund.objects.get(pk=refund.pk)) == "unsubmitted"
    assert Payment.objects.get(pk=payment.pk).review_reason == "desk_unreachable"
    assert len(STATE.ops("refund")) == 1


def test_a_refund_last_seen_under_a_mismatch_is_flagged_when_it_stops(setup, events):
    _conf(setup, PAYMENT_POLL_GIVE_UP_SECONDS=7200, PAYMENT_POLL_TAIL_SECONDS=0)
    payment = _paid()
    refund = _pending_refund(payment)
    _replace_desk(setup)
    PaymentRefund.objects.filter(pk=refund.pk).update(updated_at=_ago(hours=1))
    payments.poll_payments()                                    # marked
    _merchants(setup, desk_ref=DESK_1, recipient_name="Recipient B")
    PaymentRefund.objects.filter(pk=refund.pk).update(created_at=_ago(hours=3),
                                                      updated_at=_ago(hours=1),
                                                      next_check_at=_ago(seconds=1))
    STATE.fail_next = ["transport"]                             # its last look gets no answer
    payments.poll_payments()                                    # and it stops
    assert PaymentRefund.objects.get(pk=refund.pk).poll_gave_up_at is not None
    assert Payment.objects.get(pk=payment.pk).review_reason == "desk_unreachable"
    assert _needs_review_reasons(events) == ["desk_unreachable", "poll_gave_up"]


def _without_merchant(setup):
    saved = setup.STAPEL_BILLING
    _conf(setup, MERCHANTS={k: v for k, v in saved["MERCHANTS"].items() if k != host.SCOPE_B})
    return saved


def test_a_missing_merchant_is_the_desk_condition(setup, events):
    _conf(setup, PAYMENT_POLL_GIVE_UP_SECONDS=7200, PAYMENT_DESK_CHANGE_GRACE_SECONDS=0)
    payment, _ = _create(key="k-none")
    STATE.set_status(payment.provider_ref, "succeeded")
    saved = _without_merchant(setup)
    assert _callback(payment.provider_ref) == (503, "error")
    row = Payment.objects.get(pk=payment.pk)
    assert (row.last_error, row.review_reason) == ("desk_changed", "desk_changed")
    _poll_at_age(payment, hours=3)
    row.refresh_from_db()
    assert (row.status, row.review_reason) == ("pending", "desk_unreachable")
    assert row.poll_tail_at is not None and row.next_check_at is not None
    assert _needs_review_reasons(events) == ["desk_changed", "desk_unreachable"]
    setup.STAPEL_BILLING = saved
    assert payments.refresh_payment(Payment.objects.get(pk=payment.pk)) == "applied"
    row.refresh_from_db()
    assert (row.status, row.needs_review) == ("succeeded", False)


def test_a_missing_merchant_flag_clears_when_it_returns(setup, events):
    _conf(setup, PAYMENT_DESK_CHANGE_GRACE_SECONDS=0)
    payment, _ = _create(key="k-none2")
    saved = _without_merchant(setup)
    _due(payment)
    payments.poll_payments()
    assert Payment.objects.get(pk=payment.pk).review_reason == "desk_changed"
    setup.STAPEL_BILLING = saved
    _due(payment)
    payments.poll_payments()
    row = Payment.objects.get(pk=payment.pk)
    assert (row.needs_review, row.last_error) == (False, "")


def test_a_pending_refund_without_a_merchant_is_flagged_at_its_stop(setup, events):
    _conf(setup, PAYMENT_POLL_GIVE_UP_SECONDS=7200, PAYMENT_POLL_TAIL_SECONDS=0)
    payment = _paid()
    refund = _pending_refund(payment)
    _without_merchant(setup)
    PaymentRefund.objects.filter(pk=refund.pk).update(created_at=_ago(hours=3),
                                                      updated_at=_ago(hours=1))
    payments.poll_payments()
    assert PaymentRefund.objects.get(pk=refund.pk).poll_gave_up_at is not None
    assert Payment.objects.get(pk=payment.pk).review_reason == "desk_unreachable"
    assert _needs_review_reasons(events) == ["desk_unreachable", "poll_gave_up"]


def test_a_resolver_that_raises_is_a_transient_error(setup, monkeypatch):
    payment, _ = _create(key="k-raise")

    def broken(scope_key):
        raise RuntimeError("resolver down")
    monkeypatch.setattr(payments, "resolve_merchant", broken)
    with pytest.raises(RuntimeError):
        payments.refresh_payment(Payment.objects.get(pk=payment.pk))
    _due(payment)
    assert payments.poll_payments()["errors"] == 1
    row = Payment.objects.get(pk=payment.pk)
    assert (row.desk_changed_at, row.last_error, row.needs_review) == (None, "", False)


def test_each_desk_unreachable_episode_raises_its_fact(setup, events):
    _conf(setup, PAYMENT_POLL_GIVE_UP_SECONDS=7200)
    payment = _paid()
    for episode in (1, 2):
        _replace_desk(setup)
        assert _callback(payment.provider_ref) == (503, "error")
        Payment.objects.filter(pk=payment.pk).update(desk_changed_at=_ago(hours=3),
                                                     next_check_at=_ago(seconds=1))
        payments.poll_payments()
        assert Payment.objects.get(pk=payment.pk).review_reason == "desk_unreachable"
        _merchants(setup, desk_ref=DESK_1, recipient_name="Recipient B")
        payments.refresh_payment(Payment.objects.get(pk=payment.pk))
        assert Payment.objects.get(pk=payment.pk).needs_review is False
        assert _needs_review_reasons(events).count("desk_unreachable") == episode


@pytest.mark.parametrize("grace", [0, 5])
def test_a_measurement_clears_a_desk_flag_raised_while_it_ran(setup, events, monkeypatch, grace):
    _conf(setup, PAYMENT_DESK_CHANGE_GRACE_SECONDS=grace)
    payment, _ = _create(key="k-inflight")
    STATE.set_status(payment.provider_ref, "succeeded")
    real = FakeProvider.fetch_payment

    def slow(provider, *, merchant, provider_ref):
        _replace_desk(setup)                                    # another worker sees a new desk
        _due(payment)
        payments.poll_payments()
        Payment.objects.filter(pk=payment.pk).update(desk_changed_at=_ago(seconds=10))
        _due(payment)
        payments.poll_payments()
        _merchants(setup, desk_ref=DESK_1, recipient_name="Recipient B")
        return real(provider, merchant=merchant, provider_ref=provider_ref)
    monkeypatch.setattr(FakeProvider, "fetch_payment", slow)
    assert _callback(payment.provider_ref) == (200, "applied")
    row = Payment.objects.get(pk=payment.pk)
    assert (row.status, row.needs_review, row.review_reason) == ("succeeded", False, "")
    completed = [p for n, p in _ref_events(events) if n == "payment.completed"]
    assert len(completed) == 1 and "review_reason" not in completed[0]


def test_a_stale_desk_stamp_on_a_settled_row_does_not_block_the_re_measurement(setup, events):
    payment = _paid()
    Payment.objects.filter(pk=payment.pk).update(desk_changed_at=_ago(hours=1),
                                                 next_check_at=None)
    _replace_desk(setup)
    STATE.set_status(payment.provider_ref, "cancelled", reason="reversal")
    assert _callback(payment.provider_ref) == (503, "error")
    row = Payment.objects.get(pk=payment.pk)
    assert row.next_check_at is not None and row.last_error == "desk_changed"
    _merchants(setup, desk_ref=DESK_1, recipient_name="Recipient B")
    _due(row)
    payments.poll_payments()
    assert Payment.objects.get(pk=payment.pk).review_reason == "status_after_success"


def test_a_scheduled_re_measurement_is_not_moved_by_more_callbacks(setup):
    payment = _paid()
    _replace_desk(setup)
    _callback(payment.provider_ref)
    first = Payment.objects.get(pk=payment.pk)
    _callback(payment.provider_ref)
    again = Payment.objects.get(pk=payment.pk)
    assert (again.next_check_at, again.check_attempts) == (first.next_check_at, first.check_attempts)


@pytest.mark.parametrize("failure", ["rejected", "transport"])
def test_a_re_measurement_that_never_reads_ends_at_its_horizon(setup, events, failure):
    _conf(setup, PAYMENT_POLL_GIVE_UP_SECONDS=7200, PAYMENT_POLL_TAIL_SECONDS=0)
    payment = _scheduled_final(setup)
    if failure == "rejected":
        STATE.objects[payment.provider_ref]["payment_id"] = "00000000-0000-0000-0000-000000000000"
    for hours in (1, 3):
        if failure == "transport":
            STATE.fail_next = ["transport"]
        Payment.objects.filter(pk=payment.pk).update(desk_changed_at=_ago(hours=hours),
                                                     next_check_at=_ago(seconds=1))
        payments.poll_payments()
    row = Payment.objects.get(pk=payment.pk)
    assert (row.next_check_at, row.review_reason) == (None, "desk_unreachable")
    assert row.poll_gave_up_at is not None and row.status == "succeeded"
    assert _needs_review_reasons(events) == ["desk_unreachable", "poll_gave_up"]


def test_an_open_row_whose_object_is_rejected_stops_at_its_horizon(setup, events):
    _conf(setup, PAYMENT_POLL_GIVE_UP_SECONDS=7200, PAYMENT_POLL_TAIL_SECONDS=0)
    payment, _ = _create(key="k-rej-open")
    STATE.objects[payment.provider_ref]["payment_id"] = "00000000-0000-0000-0000-000000000000"
    _poll_at_age(payment, hours=1)
    assert Payment.objects.get(pk=payment.pk).next_check_at > timezone.now()
    _poll_at_age(payment, hours=3)
    row = Payment.objects.get(pk=payment.pk)
    assert (row.status, row.next_check_at) == ("pending", None)
    assert (row.needs_review, row.review_reason) == (True, "poll_gave_up")  # never silently
    assert row.poll_gave_up_at is not None
    assert _needs_review_reasons(events) == ["poll_gave_up"]


def test_waiting_rows_are_compared_oldest_first(setup):
    _conf(setup, PAYMENT_POLL_BATCH=1)                         # 10 comparisons per run
    rows = [_live_payment(f"o{i}").pk for i in range(12)]
    _replace_desk(setup)
    for i, pk in enumerate(rows):
        Payment.objects.filter(pk=pk).update(last_error="desk_changed",
                                             next_check_at=_ago(minutes=60 - i))
    payments.poll_payments()
    later = timezone.now()
    oldest = Payment.objects.filter(pk__in=rows[:10])
    assert all(r.next_check_at > later for r in oldest)
    assert all(r.next_check_at < later for r in Payment.objects.filter(pk__in=rows[10:]))


def test_a_late_row_matched_but_never_measured_by_its_horizon_is_desk_unreachable(setup, events):
    """The desk is back, but the row saw a mismatch and no fetch through the
    desk answered before the horizon: the stop is the desk's uncertainty.
    The next measurement clears it and the late reason shows again."""
    _conf(setup, PAYMENT_POLL_GIVE_UP_SECONDS=3600)
    STATE.fail_next = ["lost"]
    with pytest.raises(payments.PaymentError):
        _create(key="k-late-tr")
    row = Payment.objects.get()
    _poll_at_age(row, hours=2)
    (ref,) = STATE.objects
    assert _callback(ref, payment_id=str(row.pk)) == (200, "review")   # late_submit
    _replace_desk(setup)
    _due(row)
    payments.poll_payments()                                    # marked, stamped
    _merchants(setup, desk_ref=DESK_1, recipient_name="Recipient B")
    row.status_changes.filter(reason="late_submit").update(created_at=_ago(hours=2))
    STATE.fail_next = ["transport"]
    _due(row)
    payments.poll_payments()
    row.refresh_from_db()
    assert row.review_reason == "desk_unreachable"
    assert row.poll_tail_at is not None and row.next_check_at is not None
    assert _needs_review_reasons(events) == ["late_submit", "desk_unreachable"]
    assert payments.refresh_payment(row) == "duplicate"
    row.refresh_from_db()
    assert (row.needs_review, row.review_reason, row.desk_changed_at) == (True, "late_submit", None)


def test_a_late_row_never_mismatched_keeps_its_late_reason_at_its_horizon(setup, events):
    _conf(setup, PAYMENT_POLL_GIVE_UP_SECONDS=3600)
    STATE.fail_next = ["lost"]
    with pytest.raises(payments.PaymentError):
        _create(key="k-late-plain")
    row = Payment.objects.get()
    _poll_at_age(row, hours=2)
    (ref,) = STATE.objects
    assert _callback(ref, payment_id=str(row.pk)) == (200, "review")   # late_submit
    row.status_changes.filter(reason="late_submit").update(created_at=_ago(hours=2))
    STATE.fail_next = ["transport"]
    _due(row)
    payments.poll_payments()
    row.refresh_from_db()
    assert row.review_reason == "late_submit"
    assert row.poll_tail_at is not None and row.next_check_at is not None
    assert _needs_review_reasons(events) == ["late_submit"]


def test_a_desk_match_clears_the_flag_even_when_the_fetch_then_fails(setup):
    _conf(setup, PAYMENT_DESK_CHANGE_GRACE_SECONDS=0)
    payment, _ = _create(key="k-match-fail")
    _replace_desk(setup)
    _due(payment)
    payments.poll_payments()
    assert Payment.objects.get(pk=payment.pk).review_reason == "desk_changed"
    _merchants(setup, desk_ref=DESK_1, recipient_name="Recipient B")
    STATE.fail_next = ["transport"]
    _due(payment)
    payments.poll_payments()
    row = Payment.objects.get(pk=payment.pk)
    assert (row.needs_review, row.last_error) == (False, "fetch: fake fetch: connection reset")


def test_a_refund_owed_flag_waits_for_every_stopped_refund(setup):
    _conf(setup, PAYMENT_POLL_GIVE_UP_SECONDS=7200, PAYMENT_POLL_TAIL_SECONDS=0)
    payment = _paid()
    first = _pending_refund(payment, key="r-a")
    second = _pending_refund(payment, key="r-b")
    _replace_desk(setup)
    PaymentRefund.objects.update(created_at=_ago(hours=3), updated_at=_ago(hours=1))
    payments.poll_payments()
    assert PaymentRefund.objects.filter(poll_gave_up_at__isnull=False,
                                        next_check_at__isnull=True).count() == 2
    assert Payment.objects.get(pk=payment.pk).review_reason == "desk_unreachable"
    _merchants(setup, desk_ref=DESK_1, recipient_name="Recipient B")
    STATE.set_refund(first.provider_ref, "succeeded")
    payments.refresh_refund(PaymentRefund.objects.get(pk=first.pk))
    assert Payment.objects.get(pk=payment.pk).review_reason == "desk_unreachable"
    STATE.set_refund(second.provider_ref, "succeeded")
    payments.refresh_refund(PaymentRefund.objects.get(pk=second.pk))
    assert Payment.objects.get(pk=payment.pk).needs_review is False


def test_a_refund_measurement_does_not_clear_the_payments_own_flag(setup):
    _conf(setup, PAYMENT_POLL_GIVE_UP_SECONDS=7200)
    payment = _paid()
    refund = _pending_refund(payment)
    _replace_desk(setup)
    assert _callback(payment.provider_ref) == (503, "error")
    Payment.objects.filter(pk=payment.pk).update(desk_changed_at=_ago(hours=3),
                                                 next_check_at=_ago(seconds=1))
    payments.poll_payments()
    row = Payment.objects.get(pk=payment.pk)
    assert row.review_reason == "desk_unreachable"
    assert row.poll_tail_at is not None and row.next_check_at is not None
    _merchants(setup, desk_ref=DESK_1, recipient_name="Recipient B")
    STATE.set_refund(refund.provider_ref, "succeeded")
    assert payments.refresh_refund(PaymentRefund.objects.get(pk=refund.pk)) == "applied"
    assert Payment.objects.get(pk=payment.pk).review_reason == "desk_unreachable"


def test_a_missing_merchant_without_a_recorded_desk_is_unavailable(setup):
    payment, _ = _create(key="k-nodesk-none")
    Payment._base_manager.filter(pk=payment.pk).update(desk_ref="")
    _without_merchant(setup)
    with pytest.raises(payments.ProviderUnavailable):
        payments.refresh_payment(Payment.objects.get(pk=payment.pk))
    assert Payment.objects.get(pk=payment.pk).last_error != "desk_changed"


def test_the_poll_counts_the_rows_waiting_on_a_desk_in_one_line(setup, caplog):
    import logging

    for i in range(3):
        host.add_invoice(f"inv-w{i}", scope=host.SCOPE_B)
        payments.create_payment(
            payer_id=f"u-w{i}", method="sbp", idempotency_key=f"k-w{i}",
            items=[{"reference_type": host.REFERENCE_TYPE, "reference_key": f"inv-w{i}"}])
    paid = _paid()
    refund = _pending_refund(paid)
    host.add_invoice("inv-nodesk", scope=host.SCOPE_B)
    plain = payments.create_payment(
        payer_id="u-nodesk", method="sbp", idempotency_key="k-nodesk",
        items=[{"reference_type": host.REFERENCE_TYPE, "reference_key": "inv-nodesk"}])[0]
    Payment._base_manager.filter(pk=plain.pk).update(desk_ref="")   # polled, compares nothing
    _replace_desk(setup)
    PaymentRefund.objects.filter(pk=refund.pk).update(updated_at=_ago(hours=1))

    def run():
        caplog.clear()
        with caplog.at_level(logging.INFO, logger="stapel_billing"):
            payments.poll_payments()
        return [r.getMessage() for r in caplog.records if "wait for the live merchant" in r.getMessage()]

    for attempt in (1, 2):
        Payment.objects.filter(status="pending").update(next_check_at=_ago(seconds=1))
        assert run() == ["billing.poll_payments: 3 payment(s) and 1 refund(s) wait for the live "
                         "merchant to match their desk; nothing is asked at the provider until "
                         "it does"], attempt
    # Refunds alone still make the line.
    Payment.objects.filter(status="pending").exclude(pk=plain.pk).update(
        next_check_at=None, poll_gave_up_at=timezone.now())     # stopped: no longer polled
    assert run() == ["billing.poll_payments: 0 payment(s) and 1 refund(s) wait for the live "
                     "merchant to match their desk; nothing is asked at the provider until it does"]
    _merchants(setup, desk_ref=DESK_1, recipient_name="Recipient B")
    PaymentRefund.objects.filter(pk=refund.pk).update(updated_at=_ago(hours=1),
                                                      next_check_at=_ago(seconds=1))
    assert run() == []


def test_an_unknown_review_reason_is_never_displaced(setup):
    payment, _ = _create(key="k-host-reason")
    row = Payment.objects.get(pk=payment.pk)
    Payment.objects.filter(pk=row.pk).update(needs_review=True, review_reason="host_hold")
    row.refresh_from_db()
    payments._flag_review(row, "amount_mismatch", "poll", "", row.status)
    assert row.review_reason == "host_hold"


# ─── Review-reason precedence ─────────────────────────────────────────


def test_every_review_reason_has_one_rank():
    reasons = {v for k, v in vars(payments).items()
               if k.startswith("REVIEW_") and isinstance(v, str)}
    assert reasons == set(payments.REVIEW_PRECEDENCE)
    assert len(payments.REVIEW_PRECEDENCE) == len(reasons)
    assert payments.REVIEW_PRECEDENCE[-3:] == ("late_success", "late_submit", "desk_changed")


_PAIRS = [(a, b) for a in payments.REVIEW_PRECEDENCE for b in payments.REVIEW_PRECEDENCE if a != b]


@pytest.mark.parametrize("first,second", _PAIRS, ids=[f"{a}-then-{b}" for a, b in _PAIRS])
def test_the_higher_review_reason_holds_the_slot(setup, first, second):
    payment, _ = _create()
    row = Payment.objects.get(pk=payment.pk)
    assert payments._flag_review(row, first, "poll", "", row.status) is True
    assert payments._flag_review(row, second, "poll", "", row.status) is True
    assert payments._flag_review(row, second, "poll", "", row.status) is False
    rank = payments.REVIEW_PRECEDENCE.index
    assert row.needs_review is True
    assert row.review_reason == (first if rank(first) < rank(second) else second)
    history = list(row.status_changes.order_by("created_at", "id").values_list("reason", flat=True))
    assert [r for r in history if r in payments.REVIEW_PRECEDENCE] == [first, second, second]


def test_a_late_success_for_another_amount_shows_the_money_contradiction(setup, events):
    STATE.fail_next = ["lost"]
    with pytest.raises(payments.PaymentError):
        _create(key="k-late-amt")
    row = Payment.objects.get()
    Payment.objects.filter(pk=row.pk).update(created_at=_ago(hours=24), next_check_at=_ago(seconds=1))
    payments.poll_payments()
    (ref,) = STATE.objects
    STATE.set_status(ref, "pending", amount_minor=1)
    assert _callback(ref, payment_id=str(row.pk)) == (200, "review")
    STATE.set_status(ref, "succeeded", amount_minor=1)
    assert _callback(ref) == (200, "review")
    row.refresh_from_db()
    assert (row.status, row.needs_review, row.review_reason) == ("succeeded", True, "amount_mismatch")
    assert _needs_review_reasons(events) == ["late_submit", "late_success", "amount_mismatch"]
    assert [n for n, _ in _ref_events(events)].count("payment.completed") == 0
    assert _callback(ref) == (200, "duplicate")
    assert len(_needs_review_reasons(events)) == 3


def test_a_desk_flag_clears_itself_when_the_desk_matches(setup, events):
    _conf(setup, PAYMENT_DESK_CHANGE_GRACE_SECONDS=0)
    payment, _ = _create(key="k-clear")
    _replace_desk(setup)
    assert payments.refresh_payment(Payment.objects.get(pk=payment.pk)) == "desk_changed"
    row = Payment.objects.get(pk=payment.pk)
    assert (row.needs_review, row.review_reason) == (True, "desk_changed")
    _merchants(setup, desk_ref=DESK_1, recipient_name="Recipient B")
    assert payments.refresh_payment(row) == "duplicate"
    row.refresh_from_db()
    assert (row.needs_review, row.review_reason, row.desk_changed_at) == (False, "", None)
    assert list(row.status_changes.filter(reason__startswith="desk_").order_by("created_at", "id")
                .values_list("reason", "applied")) == [("desk_changed", False),
                                                       ("desk_matched", False)]
    assert _needs_review_reasons(events) == ["desk_changed"]


def test_a_desk_flag_without_its_marker_clears_when_the_desk_matches(setup, events):
    """The flag alone (the marker was overwritten meanwhile) is enough for a
    match to clear it, before and without a measurement."""
    _conf(setup, PAYMENT_DESK_CHANGE_GRACE_SECONDS=0)
    payment, _ = _create(key="k-clear-flag-only")
    _replace_desk(setup)
    assert payments.refresh_payment(Payment.objects.get(pk=payment.pk)) == "desk_changed"
    Payment.objects.filter(pk=payment.pk).update(last_error="fetch: connection reset")
    _merchants(setup, desk_ref=DESK_1, recipient_name="Recipient B")
    STATE.fail_next = ["transport"]                             # matched, not measured
    with pytest.raises(payments.ProviderUnavailable):
        payments.refresh_payment(Payment.objects.get(pk=payment.pk))
    row = Payment.objects.get(pk=payment.pk)
    assert (row.needs_review, row.review_reason) == (False, "")
    assert row.desk_changed_at is not None
    assert row.status_changes.filter(reason="desk_matched").count() == 1


def test_a_higher_reason_keeps_the_payment_in_review_after_the_desk_matches(setup, events):
    _conf(setup, PAYMENT_DESK_CHANGE_GRACE_SECONDS=0, HELD_PAYMENT_POLICY="wait")
    payment, _ = _create(key="k-keep")
    STATE.set_status(payment.provider_ref, "pending", amount_minor=1, held=True)
    assert _callback(payment.provider_ref) == (200, "review")
    _replace_desk(setup)
    assert _callback(payment.provider_ref) == (503, "error")
    row = Payment.objects.get(pk=payment.pk)
    assert (row.status, row.needs_review, row.review_reason) == ("pending", True, "held_amount_mismatch")
    assert row.status_changes.filter(reason="desk_changed").count() == 1
    _merchants(setup, desk_ref=DESK_1, recipient_name="Recipient B")
    _callback(payment.provider_ref)
    row.refresh_from_db()
    assert (row.needs_review, row.review_reason, row.desk_changed_at) == (
        True, "held_amount_mismatch", None)
    assert not row.status_changes.filter(reason="desk_matched").exists()
    assert _needs_review_reasons(events) == ["held_amount_mismatch", "desk_changed"]


def test_after_a_resolved_mismatch_a_success_is_clean_and_a_contradiction_is_named(setup, events):
    _conf(setup, PAYMENT_DESK_CHANGE_GRACE_SECONDS=0)
    host.add_invoice("inv-c", scope=host.SCOPE_B)
    clean, _ = _create(key="k-c1")
    other, _ = payments.create_payment(
        payer_id="u-2", method="sbp", idempotency_key="k-c2",
        items=[{"reference_type": host.REFERENCE_TYPE, "reference_key": "inv-c"}])
    Payment.objects.update(next_check_at=_ago(seconds=1))
    _replace_desk(setup)
    payments.poll_payments()
    assert Payment.objects.filter(needs_review=True, review_reason="desk_changed").count() == 2
    _merchants(setup, desk_ref=DESK_1, recipient_name="Recipient B")
    STATE.set_status(clean.provider_ref, "succeeded")
    STATE.set_status(other.provider_ref, "succeeded", amount_minor=1)
    assert _callback(clean.provider_ref) == (200, "applied")
    assert _callback(other.provider_ref) == (200, "review")
    facts = {(n, p["payment_id"]): p for n, p in _ref_events(events)}
    done = facts[("payment.completed", str(clean.id))]
    assert "needs_review" not in done and "review_reason" not in done
    assert facts[("payment.needs_review", str(other.id))]["review_reason"] == "amount_mismatch"
    assert Payment.objects.get(pk=clean.pk).needs_review is False


def test_an_intent_in_review_for_a_higher_reason_is_not_resubmitted_and_expires(setup):
    STATE.fail_next = ["transport"]
    with pytest.raises(payments.PaymentError):
        _create(key="k-blocked")
    row = Payment.objects.get()
    Payment.objects.filter(pk=row.pk).update(needs_review=True, review_reason="late_submit",
                                             next_check_at=_ago(seconds=1))
    again, _ = _create(key="k-blocked")
    assert (again.status, again.provider_ref) == ("created", "")
    assert payments.refresh_payment(Payment.objects.get(pk=row.pk)) == "in_progress"
    assert len(STATE.ops("create")) == 1
    # Its one end is the expiry, whatever review it carries.
    Payment.objects.filter(pk=row.pk).update(created_at=_ago(hours=24))
    assert payments.refresh_payment(Payment.objects.get(pk=row.pk)) == "applied"
    row.refresh_from_db()
    assert (row.status, row.status_reason, row.review_reason) == (
        "expired", "provider_unconfirmed", "late_submit")
    assert len(STATE.ops("create")) == 1


# ─── A flapping desk ──────────────────────────────────────────────────


@pytest.mark.parametrize("grace,episodes,facts", [(3600, 0, 0), (0, 50, 1)])
def test_a_flapping_desk_notifies_at_most_once_a_day(setup, events, grace, episodes, facts):
    _conf(setup, PAYMENT_DESK_CHANGE_GRACE_SECONDS=grace)
    payment, _ = _create(key="k-flap")
    for i in range(100):
        _merchants(setup, desk_ref=DESK_2 if i % 2 == 0 else DESK_1)
        payments.refresh_payment(Payment.objects.get(pk=payment.pk))
    row = Payment.objects.get(pk=payment.pk)
    assert (row.needs_review, row.desk_changed_at) == (False, None)
    assert row.status_changes.filter(reason="desk_changed").count() == episodes
    assert row.status_changes.filter(reason="desk_matched").count() == episodes
    assert len(_needs_review_reasons(events)) == facts
    # Bounded by the horizon like any row: past it, polling slows into the tail.
    Payment.objects.filter(pk=row.pk).update(created_at=_ago(days=4), next_check_at=_ago(seconds=1))
    payments.poll_payments()
    row = Payment.objects.get(pk=row.pk)
    assert row.poll_tail_at is not None and row.next_check_at > timezone.now()
    assert len(_needs_review_reasons(events)) == facts
    if grace == 0:
        # A day after the last fact a new episode notifies again.
        Payment.objects.filter(pk=row.pk).update(desk_notified_at=_ago(hours=24, seconds=1),
                                                 created_at=timezone.now())
        _merchants(setup, desk_ref=DESK_2)
        payments.refresh_payment(Payment.objects.get(pk=row.pk))
        assert _needs_review_reasons(events) == ["desk_changed", "desk_changed"]


# ─── Desk evidence: one field per object, cleared only by a measurement ──


def _refund_owed_flag(setup, *, paid_out=True):
    """A pending refund that saw the mismatch and stopped under it: the
    payment's ``desk_unreachable`` is owed to the refund."""
    _conf(setup, PAYMENT_POLL_GIVE_UP_SECONDS=7200, PAYMENT_POLL_TAIL_SECONDS=0)
    payment = _paid()
    refund = _pending_refund(payment)
    if paid_out:
        STATE.set_refund(refund.provider_ref, "succeeded")
    _replace_desk(setup)
    PaymentRefund.objects.filter(pk=refund.pk).update(created_at=_ago(hours=3),
                                                      updated_at=_ago(hours=1))
    payments.poll_payments()
    refund.refresh_from_db()
    assert (refund.poll_gave_up_at is not None, refund.desk_changed_at is not None) == (True, True)
    assert Payment.objects.get(pk=payment.pk).review_reason == "desk_unreachable"
    return payment, refund


@pytest.mark.parametrize("via", ["refresh_refund", "refund_callback"])
def test_a_transient_refund_failure_keeps_the_refund_owed_flag(setup, events, via):
    payment, refund = _refund_owed_flag(setup)
    _merchants(setup, desk_ref=DESK_1, recipient_name="Recipient B")
    STATE.fail_next = ["transport"]
    if via == "refresh_refund":
        with pytest.raises(payments.ProviderUnavailable):
            payments.refresh_refund(PaymentRefund.objects.get(pk=refund.pk))
    else:
        answer = payments.handle_callback(
            "fake", body=STATE.refund_notification(refund.provider_ref),
            headers={SIGNATURE_HEADER: SIGNATURE_OK}, source_ip="192.0.2.10")
        assert answer == (503, "error")
    refund.refresh_from_db()
    assert refund.desk_changed_at is not None                   # not answered: still evidence
    assert payments.refresh_payment(Payment.objects.get(pk=payment.pk)) == "duplicate"
    payments.poll_payments()                                    # the refund stays stopped
    row = Payment.objects.get(pk=payment.pk)
    assert (row.needs_review, row.review_reason) == (True, "desk_unreachable")
    assert _needs_review_reasons(events) == ["desk_unreachable", "poll_gave_up"]
    assert payments.refresh_refund(PaymentRefund.objects.get(pk=refund.pk)) == "applied"
    row.refresh_from_db()
    assert (row.needs_review, row.refunded_minor) == (False, 1000)
    assert PaymentRefund.objects.get(pk=refund.pk).desk_changed_at is None
    assert row.status_changes.filter(reason="desk_measured").count() == 1


@pytest.mark.parametrize("refund_answer", ["rejected", "succeeded"])
def test_a_payment_owed_flag_is_not_cleared_by_a_refund_after_a_failed_refresh(
        setup, events, refund_answer):
    _conf(setup, PAYMENT_POLL_GIVE_UP_SECONDS=7200)
    payment = _paid()
    _replace_desk(setup)
    STATE.set_status(payment.provider_ref, "cancelled", reason="reversal")
    assert _callback(payment.provider_ref) == (503, "error")
    Payment.objects.filter(pk=payment.pk).update(desk_changed_at=_ago(hours=3),
                                                 next_check_at=_ago(seconds=1))
    payments.poll_payments()
    assert Payment.objects.get(pk=payment.pk).review_reason == "desk_unreachable"
    _merchants(setup, desk_ref=DESK_1, recipient_name="Recipient B")
    STATE.fail_next = ["transport"]
    with pytest.raises(payments.ProviderUnavailable):
        payments.refresh_payment(Payment.objects.get(pk=payment.pk))
    if refund_answer == "rejected":
        STATE.fail_next = ["reject"]
    payments.refund_payment(payment.pk, idempotency_key="r-after", amount_minor=1000)
    row = Payment.objects.get(pk=payment.pk)
    assert (row.needs_review, row.review_reason) == (True, "desk_unreachable")
    assert row.status_changes.filter(reason="desk_measured").count() == 0
    # Measured through the desk: the reversal is recorded.
    payments.refresh_payment(row)
    row.refresh_from_db()
    assert (row.status, row.review_reason, row.desk_changed_at) == (
        "succeeded", "status_after_success", None)


def test_a_desk_match_alone_keeps_the_evidence(setup):
    payment, _ = _create(key="k-match-only")
    _replace_desk(setup)
    _due(payment)
    payments.poll_payments()
    stamped = Payment.objects.get(pk=payment.pk).desk_changed_at
    assert stamped is not None
    _merchants(setup, desk_ref=DESK_1, recipient_name="Recipient B")
    STATE.fail_next = ["transport"]
    _due(payment)
    payments.poll_payments()
    row = Payment.objects.get(pk=payment.pk)
    assert (row.last_error, row.desk_changed_at) == ("fetch: fake fetch: connection reset", stamped)
    _due(row)
    payments.poll_payments()                                    # measured through the desk
    assert Payment.objects.get(pk=payment.pk).desk_changed_at is None


@pytest.mark.parametrize("back_before_horizon", [timedelta(minutes=15), timedelta(hours=1)])
def test_an_open_payment_unread_after_a_mismatch_is_desk_unreachable_at_its_horizon(
        setup, events, back_before_horizon):
    _conf(setup, PAYMENT_POLL_GIVE_UP_SECONDS=7200)
    payment, _ = _create(key="k-back-late")
    _replace_desk(setup)
    STATE.set_status(payment.provider_ref, "succeeded")          # paid; callbacks lost
    _poll_at_age(payment, minutes=30)
    _merchants(setup, desk_ref=DESK_1, recipient_name="Recipient B")
    for age in (timedelta(hours=2) - back_before_horizon, timedelta(hours=2, minutes=30)):
        STATE.fail_next = ["transport"]
        _poll_at_age(payment, seconds=int(age.total_seconds()))
    row = Payment.objects.get(pk=payment.pk)
    assert (row.status, row.review_reason) == ("pending", "desk_unreachable")
    assert row.poll_tail_at is not None and row.next_check_at is not None
    assert _needs_review_reasons(events) == ["desk_unreachable"]
    assert payments.refresh_payment(row) == "applied"
    row.refresh_from_db()
    assert (row.status, row.needs_review) == ("succeeded", False)
    completed = [p for n, p in _ref_events(events) if n == "payment.completed"]
    assert len(completed) == 1 and "review_reason" not in completed[0]


def test_a_refund_stopped_without_desk_evidence_does_not_hold_the_flag(setup, events):
    _conf(setup, PAYMENT_POLL_GIVE_UP_SECONDS=7200, PAYMENT_POLL_TAIL_SECONDS=0)
    payment = _paid()
    refund = _pending_refund(payment)
    PaymentRefund.objects.filter(pk=refund.pk).update(created_at=_ago(hours=3),
                                                      updated_at=_ago(hours=1))
    payments.poll_payments()                                    # stops, desk matching
    stopped = PaymentRefund.objects.get(pk=refund.pk)
    assert (stopped.poll_gave_up_at is not None, stopped.desk_changed_at) == (True, None)
    _replace_desk(setup)
    assert _callback(payment.provider_ref) == (503, "error")
    Payment.objects.filter(pk=payment.pk).update(desk_changed_at=_ago(hours=3),
                                                 next_check_at=_ago(seconds=1))
    payments.poll_payments()
    assert Payment.objects.get(pk=payment.pk).review_reason == "desk_unreachable"
    _merchants(setup, desk_ref=DESK_1, recipient_name="Recipient B")
    assert payments.refresh_payment(Payment.objects.get(pk=payment.pk)) == "duplicate"
    row = Payment.objects.get(pk=payment.pk)
    # The stopped refund still owes its own poll_gave_up, never desk_unreachable.
    assert (row.needs_review, row.review_reason) == (True, "poll_gave_up")
    assert PaymentRefund.objects.get(pk=refund.pk).poll_gave_up_at is not None


def test_a_pending_refund_waiting_on_its_desk_holds_the_flag(setup, events):
    """Not stopped, only waiting: its evidence still owes the payment's flag."""
    _conf(setup, PAYMENT_POLL_GIVE_UP_SECONDS=7200)
    payment = _paid()
    refund = _pending_refund(payment)
    _replace_desk(setup)
    PaymentRefund.objects.filter(pk=refund.pk).update(updated_at=_ago(hours=1))
    payments.poll_payments()
    assert PaymentRefund.objects.get(pk=refund.pk).last_error == "desk_changed"
    assert _callback(payment.provider_ref) == (503, "error")
    Payment.objects.filter(pk=payment.pk).update(desk_changed_at=_ago(hours=3),
                                                 next_check_at=_ago(seconds=1))
    payments.poll_payments()
    assert Payment.objects.get(pk=payment.pk).review_reason == "desk_unreachable"
    _merchants(setup, desk_ref=DESK_1, recipient_name="Recipient B")
    assert payments.refresh_payment(Payment.objects.get(pk=payment.pk)) == "duplicate"
    assert Payment.objects.get(pk=payment.pk).review_reason == "desk_unreachable"
    STATE.set_refund(refund.provider_ref, "succeeded")
    assert payments.refresh_refund(PaymentRefund.objects.get(pk=refund.pk)) == "applied"
    assert Payment.objects.get(pk=payment.pk).needs_review is False


def test_a_refund_matched_but_never_answered_by_its_horizon_is_desk_unreachable(setup, events):
    _conf(setup, PAYMENT_POLL_GIVE_UP_SECONDS=7200, PAYMENT_POLL_TAIL_SECONDS=0)
    payment = _paid()
    refund = _pending_refund(payment)
    _replace_desk(setup)
    PaymentRefund.objects.filter(pk=refund.pk).update(created_at=_ago(hours=1),
                                                      updated_at=_ago(hours=1))
    payments.poll_payments()
    refund.refresh_from_db()
    assert refund.last_error == "desk_changed"
    stamped = refund.desk_changed_at
    _merchants(setup, desk_ref=DESK_1, recipient_name="Recipient B")
    STATE.fail_next = ["transport"]                             # the desk matches, the fetch fails
    PaymentRefund.objects.filter(pk=refund.pk).update(created_at=_ago(hours=1, minutes=30),
                                                      updated_at=_ago(hours=1),
                                                      next_check_at=_ago(seconds=1))
    payments.poll_payments()
    refund.refresh_from_db()
    assert refund.last_error not in ("", "desk_changed") and refund.desk_changed_at == stamped
    STATE.fail_next = ["transport"]                             # its last look gets no answer
    PaymentRefund.objects.filter(pk=refund.pk).update(created_at=_ago(hours=3),
                                                      updated_at=_ago(hours=1),
                                                      next_check_at=_ago(seconds=1))
    payments.poll_payments()
    refund.refresh_from_db()
    assert (refund.status, refund.next_check_at) == ("pending", None)
    assert refund.poll_gave_up_at is not None and refund.desk_changed_at == stamped
    assert Payment.objects.get(pk=payment.pk).review_reason == "desk_unreachable"
    assert _needs_review_reasons(events) == ["desk_unreachable", "poll_gave_up"]


def test_a_refund_callback_without_a_merchant_records_the_refunds_evidence(setup):
    payment = _paid()
    refund = _pending_refund(payment)
    _without_merchant(setup)
    answer = payments.handle_callback(
        "fake", body=STATE.refund_notification(refund.provider_ref),
        headers={SIGNATURE_HEADER: SIGNATURE_OK}, source_ip="192.0.2.10")
    assert answer == (503, "error")
    refund.refresh_from_db()
    assert (refund.status, refund.last_error) == ("pending", "desk_changed")
    assert refund.desk_changed_at is not None


def test_a_refund_replay_during_a_mismatch_records_the_refunds_evidence(setup):
    payment = _paid()
    refund = _lost_refund(payment)
    _replace_desk(setup)
    assert _refund_refused(payment, "r-lost-answer")[2] == {"reason": "desk_changed"}
    assert PaymentRefund.objects.get(pk=refund.pk).desk_changed_at is not None
    _merchants(setup, desk_ref=DESK_1)
    STATE.fail_next = ["transport"]
    with pytest.raises(payments.PaymentError):
        payments.refund_payment(payment.id, idempotency_key="r-lost-answer", amount_minor=1000)
    assert PaymentRefund.objects.get(pk=refund.pk).desk_changed_at is not None
    # Any answer for the refund through the desk (here: still pending) ends it.
    assert payments.refund_payment(payment.id, idempotency_key="r-lost-answer",
                                   amount_minor=1000).status == "pending"
    assert PaymentRefund.objects.get(pk=refund.pk).desk_changed_at is None


def test_a_resolver_raising_at_a_refunds_give_up_does_not_stop_the_run(setup, caplog, monkeypatch):
    _conf(setup, PAYMENT_POLL_GIVE_UP_SECONDS=7200, PAYMENT_POLL_TAIL_SECONDS=0)
    payment = _paid()
    refunds = [_pending_refund(payment, key=f"r-g{i}") for i in range(2)]
    PaymentRefund.objects.update(created_at=_ago(hours=3), updated_at=_ago(hours=1))
    waiting = _live_payment("w-raise")
    Payment.objects.filter(pk=waiting.pk).update(last_error="desk_changed",
                                                 next_check_at=timezone.now() + timedelta(hours=1))

    def broken(scope_key):
        raise RuntimeError("resolver down")
    monkeypatch.setattr(payments, "resolve_merchant", broken)
    caplog.set_level(logging.WARNING, logger="stapel_billing.payments")
    report = payments.poll_payments()
    assert report["errors"] == 2
    for refund in refunds:
        refund.refresh_from_db()
        assert (refund.poll_gave_up_at is not None, refund.desk_changed_at) == (True, None)
    row = Payment.objects.get(pk=payment.pk)
    assert (row.needs_review, row.review_reason) == (True, "poll_gave_up")   # not desk_unreachable
    assert any("wait for the live merchant" in r.getMessage() for r in caplog.records)


def test_a_callback_with_a_raising_resolver_is_asked_again_later(setup, monkeypatch):
    payment = _paid()
    refund = _pending_refund(payment)

    def broken(scope_key):
        raise RuntimeError("resolver down")
    monkeypatch.setattr(payments, "resolve_merchant", broken)
    assert _callback(payment.provider_ref) == (503, "error")
    answer = payments.handle_callback(
        "fake", body=STATE.refund_notification(refund.provider_ref),
        headers={SIGNATURE_HEADER: SIGNATURE_OK}, source_ip="192.0.2.10")
    assert answer == (503, "error")
    row = Payment.objects.get(pk=payment.pk)
    assert (row.desk_changed_at, row.next_check_at, row.needs_review) == (None, None, False)
    assert PaymentRefund.objects.get(pk=refund.pk).desk_changed_at is None


def test_rows_waiting_on_a_missing_merchant_are_flagged_after_the_grace(setup, events):
    payment, _ = _create(key="k-none-grace")
    _without_merchant(setup)
    _due(payment)
    payments.poll_payments()
    row = Payment.objects.get(pk=payment.pk)
    assert (row.last_error, row.needs_review) == ("desk_changed", False)
    Payment.objects.filter(pk=payment.pk).update(desk_changed_at=_ago(hours=2),
                                                 next_check_at=_ago(seconds=1))
    assert payments.poll_payments()["desk_changed"] == 1         # the waiting population
    row.refresh_from_db()
    assert (row.needs_review, row.review_reason) == (True, "desk_changed")
    assert _needs_review_reasons(events) == ["desk_changed"]


def test_a_new_mismatch_episode_restarts_the_grace(setup, events):
    """The evidence outlives a match; the informational grace counts from
    when the current episode began."""
    payment, _ = _create(key="k-episodes")
    _replace_desk(setup)
    _due(payment)
    payments.poll_payments()
    Payment.objects.filter(pk=payment.pk).update(desk_changed_at=_ago(hours=5))
    _merchants(setup, desk_ref=DESK_1, recipient_name="Recipient B")
    STATE.fail_next = ["transport"]
    _due(payment)
    payments.poll_payments()                                    # matched, not measured
    _replace_desk(setup)
    _due(payment)
    payments.poll_payments()
    row = Payment.objects.get(pk=payment.pk)
    assert (row.last_error, row.needs_review) == ("desk_changed", False)
    assert row.desk_changed_at > _ago(minutes=1)
    assert _needs_review_reasons(events) == []


def test_a_payer_replay_without_a_merchant_returns_the_intent_as_it_stands(setup):
    from django.contrib.auth import get_user_model

    user = get_user_model().objects.create_user(username="payer-none", password="pw")
    client = APIClient()
    client.force_authenticate(user)
    body = {"items": [{"reference_type": host.REFERENCE_TYPE, "reference_key": "inv-b"}],
            "method": "sbp", "idempotency_key": "k-http-none"}
    STATE.fail_next = ["transport"]
    assert client.post(BASE, body, format="json").status_code == 502
    _without_merchant(setup)
    again = client.post(BASE, body, format="json")
    assert again.status_code == 200
    assert (again.json()["status"], again.json()["confirmation"]) == ("created", None)
    assert len(STATE.ops("create")) == 1
    assert Payment.objects.get().last_error == "desk_changed"


def test_a_refund_without_a_merchant_is_refused_as_a_desk_change(setup):
    from django.contrib.auth import get_user_model

    payment = _paid()
    _without_merchant(setup)
    staff = get_user_model().objects.create_user(username="staff-none", password="pw",
                                                 is_staff=True)
    client = APIClient()
    client.force_authenticate(staff)
    answer = client.post(f"{BASE}/{payment.id}/refund", {"idempotency_key": "r-none"},
                         format="json")
    assert answer.status_code == 409
    assert "desk_changed" in json.dumps(answer.json())
    assert STATE.ops("refund") == [] and PaymentRefund.objects.count() == 0


# ─── An intent ends by expiry; every provider call checks the desk ───


def _lost_intent(key):
    STATE.fail_next = ["lost"]
    with pytest.raises(payments.PaymentError):
        _create(key=key)
    row = Payment.objects.get(idempotency_key=key)
    (ref,) = STATE.objects
    return row, ref


@pytest.mark.parametrize("desk_returns", [True, False])
def test_an_intent_met_by_a_callback_past_its_bound_expires(setup, events, desk_returns):
    _conf(setup, PAYMENT_POLL_GIVE_UP_SECONDS=3600)
    row, ref = _lost_intent("k-cb-bound")
    STATE.set_status(ref, "succeeded")                       # the payer paid
    Payment.objects.filter(pk=row.pk).update(created_at=_ago(hours=2))
    _replace_desk(setup)
    assert _callback(ref, payment_id=str(row.pk)) == (503, "error")
    row.refresh_from_db()
    assert (row.status, row.status_reason) == ("expired", "provider_unconfirmed")
    assert (row.needs_review, row.review_reason) == (True, "desk_unreachable")
    assert [n for n, _ in _ref_events(events)] == ["payment.failed", "payment.needs_review"]
    assert _needs_review_reasons(events) == ["desk_unreachable"]
    if desk_returns:
        _merchants(setup, desk_ref=DESK_1, recipient_name="Recipient B")
        assert payments.refresh_payment(Payment.objects.get(pk=row.pk)) == "duplicate"
        assert _callback(ref, payment_id=str(row.pk)) == (200, "review")
        row.refresh_from_db()
        assert (row.status, row.review_reason) == ("succeeded", "late_success")
    else:
        for age in (3, 30):
            Payment.objects.filter(pk=row.pk).update(created_at=_ago(hours=age))
            payments.poll_payments()
            assert payments.refresh_payment(Payment.objects.get(pk=row.pk)) == "duplicate"
        row.refresh_from_db()
        assert (row.status, row.review_reason) == ("expired", "desk_unreachable")
        assert [n for n, _ in _ref_events(events)] == ["payment.failed", "payment.needs_review"]
    assert len(STATE.ops("create")) == 1


def test_an_intent_is_never_stopped_by_the_give_up_horizon(setup):
    """The only end of an intent is the expiry: the backoff never empties its
    schedule before the bound."""
    _conf(setup, PAYMENT_POLL_GIVE_UP_SECONDS=3600)
    row, _ = _lost_intent("k-no-stop")
    _replace_desk(setup)
    for minutes in (10, 30, 50, 58):
        _poll_at_age(row, minutes=minutes)
        row.refresh_from_db()
        assert row.status == "created" and row.next_check_at is not None
        assert row.next_check_at <= row.created_at + timedelta(hours=1, seconds=1)


def test_a_failed_expiry_leaves_the_intent_scheduled(setup, monkeypatch):
    _conf(setup, PAYMENT_POLL_GIVE_UP_SECONDS=3600)
    row, _ = _lost_intent("k-expiry-raises")
    Payment.objects.filter(pk=row.pk).update(created_at=_ago(hours=2),
                                             next_check_at=_ago(seconds=1))
    real = payments._expire_unconfirmed

    def broken(payment_id, source):
        raise RuntimeError("database hiccup")
    monkeypatch.setattr(payments, "_expire_unconfirmed", broken)
    assert payments.poll_payments()["errors"] == 1
    row.refresh_from_db()
    assert (row.status, row.needs_review) == ("created", False)
    assert row.next_check_at is not None                        # not stopped like a payment
    monkeypatch.setattr(payments, "_expire_unconfirmed", real)
    Payment.objects.filter(pk=row.pk).update(next_check_at=_ago(seconds=1))
    payments.poll_payments()
    assert Payment.objects.get(pk=row.pk).status == "expired"


def test_an_intent_scheduled_past_its_bound_expires_when_met(setup, events):
    """A schedule beyond the bound (as an older worker may leave it) is not a
    lease: a refresh that meets the intent expires it at once."""
    row, _ = _lost_intent("k-far-schedule")
    Payment.objects.filter(pk=row.pk).update(created_at=_ago(hours=24),
                                             next_check_at=timezone.now() + timedelta(hours=6))
    assert payments.refresh_payment(Payment.objects.get(pk=row.pk)) == "applied"
    assert Payment.objects.get(pk=row.pk).status == "expired"
    assert [n for n, _ in _ref_events(events)] == ["payment.failed"]


def test_a_refresh_expires_a_deskless_intent_past_its_bound_without_a_merchant(setup, events):
    """The bound is checked before the merchant is looked up: an intent that
    recorded no desk expires although nothing could resolve a merchant."""
    _conf(setup, PAYMENT_POLL_GIVE_UP_SECONDS=3600)
    _merchants(setup, desk_ref="")
    row, _ = _lost_intent("k-deskless-bound")
    assert Payment.objects.get(pk=row.pk).desk_ref == ""
    _without_merchant(setup)
    Payment.objects.filter(pk=row.pk).update(created_at=_ago(hours=2),
                                             next_check_at=_ago(seconds=1))
    assert payments.refresh_payment(Payment.objects.get(pk=row.pk)) == "applied"
    row.refresh_from_db()
    assert (row.status, row.status_reason) == ("expired", "provider_unconfirmed")
    assert (row.needs_review, row.review_reason) == (False, "")
    assert [n for n, _ in _ref_events(events)] == ["payment.failed"]
    assert len(STATE.ops("create")) == 1


def test_a_refresh_expires_an_intent_past_its_bound_although_the_resolver_raises(
        setup, events, monkeypatch):
    """The bound is checked before the resolver is called: a resolver that
    raises does not keep an intent past its bound from expiring."""
    _conf(setup, PAYMENT_POLL_GIVE_UP_SECONDS=3600)
    row, _ = _lost_intent("k-resolver-bound")
    Payment.objects.filter(pk=row.pk).update(created_at=_ago(hours=2),
                                             next_check_at=_ago(seconds=1))

    def resolver_down(scope_key):
        raise RuntimeError("resolver down")
    monkeypatch.setattr(payments, "resolve_merchant", resolver_down)
    assert payments.refresh_payment(Payment.objects.get(pk=row.pk)) == "applied"
    row.refresh_from_db()
    assert (row.status, row.status_reason) == ("expired", "provider_unconfirmed")
    assert [n for n, _ in _ref_events(events)] == ["payment.failed"]
    assert len(STATE.ops("create")) == 1


def _shift(row, seconds):
    """*seconds* pass: the row's own timestamps move back."""
    p = Payment.objects.get(pk=row.pk)
    Payment.objects.filter(pk=row.pk).update(
        created_at=p.created_at - timedelta(seconds=seconds),
        next_check_at=(p.next_check_at - timedelta(seconds=seconds)) if p.next_check_at else None)


@pytest.mark.parametrize("paid", [False, True])
def test_a_claim_slightly_after_the_bound_is_not_expired_while_in_flight(
        setup, events, monkeypatch, paid):
    """The bound is checked, then the host's resolver takes seconds: no
    submit may be claimed past the bound, so the expiry never fires inside a
    running lease."""
    _conf(setup, PAYMENT_POLL_GIVE_UP_SECONDS=3600)
    row, ref = _lost_intent("k-lease-after")
    lease = payments._poll_first()
    Payment.objects.filter(pk=row.pk).update(
        created_at=timezone.now() - timedelta(seconds=3600 - 1),
        next_check_at=timezone.now() - timedelta(seconds=1))
    real_resolve = payments.resolve_merchant

    def slow_resolver(scope_key):
        _shift(row, 6)                                          # the bound passes meanwhile
        return real_resolve(scope_key)

    monkeypatch.setattr(payments, "resolve_merchant", slow_resolver)
    seen = {}
    real_create = FakeProvider.create_payment

    def in_flight(self, *, merchant, request):
        _shift(row, lease - 3)                                  # the provider is slow
        seen["expiry"] = payments._expire_unconfirmed(row.pk, "poll")   # a concurrent poll
        if paid:
            STATE.set_status(ref, "succeeded")
        return real_create(self, merchant=merchant, request=request)

    monkeypatch.setattr(FakeProvider, "create_payment", in_flight)
    # The claim past the bound is refused: the refresh expires the intent
    # itself, and nothing goes to the provider.
    assert payments.refresh_payment(Payment.objects.get(pk=row.pk)) == "applied"
    assert "expiry" not in seen and len(STATE.ops("create")) == 1
    row.refresh_from_db()
    assert (row.status, row.status_reason) == ("expired", "provider_unconfirmed")
    assert [n for n, _ in _ref_events(events)] == ["payment.failed"]


def test_a_submit_is_not_claimed_past_the_bound(setup):
    _conf(setup, PAYMENT_POLL_GIVE_UP_SECONDS=3600)
    row, _ = _lost_intent("k-claim-bound")
    Payment.objects.filter(pk=row.pk).update(created_at=_ago(seconds=3601),
                                             next_check_at=_ago(seconds=1))
    assert payments._claim_submit(Payment.objects.get(pk=row.pk)) is False
    Payment.objects.filter(pk=row.pk).update(created_at=_ago(seconds=3500))
    assert payments._claim_submit(Payment.objects.get(pk=row.pk)) is True


def test_a_payer_replay_past_the_bound_expires_the_intent(setup, events):
    _conf(setup, PAYMENT_POLL_GIVE_UP_SECONDS=3600)
    row, _ = _lost_intent("k-replay-bound")
    Payment.objects.filter(pk=row.pk).update(created_at=_ago(hours=2))
    again, created = _create(key="k-replay-bound")
    assert created is False
    assert (again.status, again.status_reason) == ("expired", "provider_unconfirmed")
    assert [n for n, _ in _ref_events(events)] == ["payment.failed"]
    assert len(STATE.ops("create")) == 1


def test_a_payer_replay_past_the_bound_waits_for_a_lease_that_may_still_run(setup, events):
    _conf(setup, PAYMENT_POLL_GIVE_UP_SECONDS=3600)
    row, _ = _lost_intent("k-replay-lease")
    Payment.objects.filter(pk=row.pk).update(created_at=_ago(seconds=3610),
                                             next_check_at=timezone.now() + timedelta(seconds=30))
    again, _ = _create(key="k-replay-lease")
    assert (again.status, again.provider_ref) == ("created", "")
    assert [n for n, _ in _ref_events(events)] == []
    assert len(STATE.ops("create")) == 1


def test_an_intent_that_lost_its_schedule_still_expires_at_its_bound(setup, events):
    row, _ = _lost_intent("k-unscheduled")
    Payment.objects.filter(pk=row.pk).update(
        created_at=_ago(hours=24), next_check_at=None, needs_review=True,
        review_reason="desk_unreachable")
    payments.poll_payments()
    row.refresh_from_db()
    assert (row.status, row.status_reason, row.next_check_at) == (
        "expired", "provider_unconfirmed", None)
    assert [n for n, _ in _ref_events(events)] == ["payment.failed"]
    assert len(STATE.ops("create")) == 1


def test_a_capture_without_a_given_merchant_checks_the_desk(setup, events):
    payment, _ = _create(key="k-capture-desk")
    STATE.set_status(payment.provider_ref, "pending", held=True)
    _replace_desk(setup)
    snapshot = FakeProvider()._snapshot(payment.provider_ref)   # measured by the host
    assert payments.apply_snapshot(payment.id, snapshot, source=payments.SOURCE_POLL) == "desk_changed"
    assert STATE.ops("capture") == []
    row = Payment.objects.get(pk=payment.pk)
    assert (row.status, row.last_error) == ("pending", "desk_changed")
    assert row.desk_changed_at is not None
    _merchants(setup, desk_ref=DESK_1, recipient_name="Recipient B")
    payments.refresh_payment(row)
    row.refresh_from_db()
    assert (row.status, row.desk_changed_at) == ("succeeded", None)
    assert len(STATE.ops("capture")) == 1


def test_a_live_merchant_without_a_desk_is_another_desk_for_a_payment_that_recorded_one(setup):
    payment = _paid()
    intent, _ = _create(key="k-nodesk-live", ref="inv-c")
    _merchants(setup, desk_ref="")
    assert _refund_refused(payment, "r-nodesk") == (
        409, "error.409.payments_unavailable", {"reason": "desk_changed"})
    assert STATE.ops("refund") == []
    fetches = len(STATE.ops("fetch"))
    assert payments.refresh_payment(Payment.objects.get(pk=intent.pk)) == "desk_changed"
    assert len(STATE.ops("fetch")) == fetches
    _merchants(setup, desk_ref=DESK_1)
    assert payments.refund_payment(payment.id, idempotency_key="r-nodesk",
                                   amount_minor=1000).status == "succeeded"


# ─── Migration ────────────────────────────────────────────────────────


@pytest.mark.django_db(transaction=True)
def test_the_migration_leaves_old_rows_not_recorded(settings):
    """0012 applied to a populated 0011-shaped table: old rows read blank.

    The suite builds its tables without migrations, so the table is put
    back into its 0011 shape first and the real 0012 migration is applied.
    """
    from django.db.migrations.loader import MigrationLoader

    settings.MIGRATION_MODULES = {"users": None}
    loader = MigrationLoader(connection)
    before = loader.project_state(("billing", "0011_reference_payments"))
    migration = loader.get_migration("billing", "0012_payment_recipient_snapshot")
    later = loader.get_migration("billing", "0014_poll_tail")
    with connection.schema_editor() as editor:
        for name in ("poll_tail_at", "poll_gave_up_at"):
            editor.remove_field(Payment, Payment._meta.get_field(name))
        for name in ("next_check_at", "poll_gave_up_at"):
            editor.remove_field(PaymentRefund, PaymentRefund._meta.get_field(name))
        for name in ("recipient_name", "desk_ref", "desk_changed_at", "desk_notified_at"):
            editor.remove_field(Payment, Payment._meta.get_field(name))
        editor.remove_field(PaymentRefund, PaymentRefund._meta.get_field("desk_changed_at"))
    OldPayment = before.apps.get_model("billing", "Payment")
    OldRefund = before.apps.get_model("billing", "PaymentRefund")
    old = OldPayment.objects.create(
        payer_id="u-old", scope_key=host.SCOPE_B, provider="fake", method="sbp",
        currency="RUB", amount_minor=1, idempotency_key="old", request_fingerprint="x",
    )
    OldRefund.objects.create(payment=old, amount_minor=1, idempotency_key="r-old")
    with connection.schema_editor() as editor:
        migration.apply(before, editor)
        later.apply(loader.project_state(("billing", "0013_payment_status_change_actor")), editor)
    row = Payment.objects.get(idempotency_key="old")
    assert (row.recipient_name, row.desk_ref) == ("", "")
    assert PaymentRefund.objects.get(idempotency_key="r-old").desk_changed_at is None
    assert [type(op).__name__ for op in migration.operations] == ["AddField"] * 5
    assert all(op.field.default == "" and op.field.db_default == "" and not op.field.null
               for op in migration.operations[:2])
    assert all(op.field.null for op in migration.operations[2:])

    # Rolling deploy: the previous release, which does not know the new
    # columns, still inserts after 0012 (its INSERT names none of them).
    new = OldPayment.objects.create(
        payer_id="u-n-1", scope_key=host.SCOPE_B, provider="fake", method="sbp",
        currency="RUB", amount_minor=1, idempotency_key="n-1", request_fingerprint="x",
    )
    OldRefund.objects.create(payment=new, amount_minor=1, idempotency_key="r-n-1")
    row = Payment.objects.get(idempotency_key="n-1")
    assert (row.recipient_name, row.desk_ref, row.desk_changed_at) == ("", "", None)
    assert PaymentRefund.objects.get(idempotency_key="r-n-1").desk_changed_at is None


def test_the_models_and_the_migrations_agree(settings):
    """What ``makemigrations --check`` sees, inside the suite (the suite
    itself builds its tables from the models)."""
    from django.apps import apps
    from django.db.migrations.autodetector import MigrationAutodetector
    from django.db.migrations.loader import MigrationLoader
    from django.db.migrations.state import ProjectState

    settings.MIGRATION_MODULES = {"users": None}
    loader = MigrationLoader(None, ignore_no_migrations=True)
    changes = MigrationAutodetector(
        loader.project_state(), ProjectState.from_apps(apps),
    ).changes(graph=loader.graph, trim_to_apps={"billing"})
    assert "billing" not in changes


def test_the_admin_shows_the_snapshot_read_only(rf):
    from django.contrib import admin

    model_admin = admin.site._registry[Payment]
    readonly = model_admin.get_readonly_fields(rf.get("/"))
    assert {"recipient_name", "desk_ref"} <= set(readonly)
    assert model_admin.has_change_permission(rf.get("/")) is False
