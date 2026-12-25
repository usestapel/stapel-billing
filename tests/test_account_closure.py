"""A closed or erased account stops being charged, or the erasure waits.

Every test drives a provider stub that keeps subscriptions the way a real
one does: a cancel can fail before it takes effect, or take effect and lose
its answer (a timeout).
"""
import json
import types
from datetime import datetime, timedelta, timezone as dt_timezone
from io import StringIO
from unittest.mock import patch

import pytest
from django.core.management import call_command

from stapel_core.comm.registry import action_registry
from stapel_core.gdpr import register_gdpr_owner

from stapel_billing.catalog import get_plan
from stapel_billing.conf import billing_settings
from stapel_billing.gdpr import OWNER, SUBJECT_TYPES, BillingGDPRProvider, erase_subject
from stapel_billing.models import (
    ErasureRelease,
    ErasureSalt,
    ProviderGrant,
    StripeWebhookEvent,
    Subscription,
    SubscriptionStatus,
    Wallet,
)
from stapel_billing.providers.base import PaymentProvider

SUB = "sub_closing"
CUS = "cus_closing"


class _State:
    def __init__(self):
        self.reset()

    def reset(self):
        self.subscriptions = {}
        self.calls = []
        #: Per operation: a queue of "fail" (raises, nothing happens) and
        #: "timeout" (takes effect, then raises).
        self.faults = {}
        self.error = ConnectionError
        #: Side effects the provider really performed, in order.
        self.effects = []
        #: Provider ids our row held when each cancel arrived.
        self.row_at_cancel = []
        self.on_cancel = None
        self.customers = {CUS}
        #: Checkout sessions: id -> "open", "complete" or "expired".
        self.sessions = {}

    def ops(self, op):
        return [ref for name, ref in self.calls if name == op]


STATE = _State()


class ClosingProvider(PaymentProvider):
    name = "closing-test"

    def create_checkout_session(self, **kwargs):
        raise AssertionError("not used")

    def create_portal_session(self, **kwargs):
        raise AssertionError("not used")

    def verify_webhook(self, payload, signature):
        return json.loads(payload)

    def _call(self, op, ref, effect):
        STATE.calls.append((op, ref))
        faults = STATE.faults.get(op) or []
        fault = faults.pop(0) if faults else None
        if fault == "fail":
            raise STATE.error(f"{op} refused")
        answer = effect()
        if fault == "timeout":
            raise STATE.error(f"{op} timed out")
        return answer

    def fetch_subscription(self, subscription_id):
        def read():
            obj = STATE.subscriptions.get(subscription_id)
            return dict(obj) if obj is not None else None

        return self._call("fetch", subscription_id, read)

    def _set(self, subscription_id, **fields):
        obj = STATE.subscriptions[subscription_id]
        if any(obj.get(key) != value for key, value in fields.items()):
            obj.update(fields)
            STATE.effects.append((subscription_id, fields))

    def cancel_subscription(self, subscription_id):
        def effect():
            self._set(subscription_id, cancel_at_period_end=True)
            if STATE.on_cancel:
                STATE.on_cancel()

        self._call("cancel_at_period_end", subscription_id, effect)

    def cancel_subscription_now(self, subscription_id):
        STATE.row_at_cancel += list(
            Subscription.objects.values_list(
                "stripe_subscription_id", "stripe_customer_id"
            )
        )
        self._call(
            "cancel_now", subscription_id,
            lambda: self._set(subscription_id, status="canceled"),
        )

    def resume_subscription(self, subscription_id):
        self._call(
            "resume", subscription_id,
            lambda: self._set(subscription_id, cancel_at_period_end=False),
        )


    def customer_exists(self, customer_id):
        return self._call("customer", customer_id, lambda: customer_id in STATE.customers)

    def expire_checkout_session(self, session_id):
        def effect():
            state = STATE.sessions.get(session_id)
            if state == "open":
                STATE.sessions[session_id] = "expired"
            return {"open": "expired", "expired": "already_expired",
                    "complete": "paid"}.get(state, "missing")

        return self._call("expire", session_id, effect)

    def checkout_session_state(self, session_id):
        return self._call(
            "state", session_id, lambda: STATE.sessions.get(session_id, "missing"))


class NoFetchProvider(ClosingProvider):
    def fetch_subscription(self, subscription_id):
        return PaymentProvider.fetch_subscription(self, subscription_id)


class PeriodEndOnlyProvider(ClosingProvider):
    """An adapter written before the two optional calls existed."""

    cancel_subscription_now = PaymentProvider.__dict__.get("cancel_subscription_now")
    resume_subscription = PaymentProvider.__dict__.get("resume_subscription")


class BareProvider(PaymentProvider):
    """A third-party adapter with the abstract methods only."""

    name = "bare-test"
    create_checkout_session = ClosingProvider.create_checkout_session
    create_portal_session = ClosingProvider.create_portal_session
    verify_webhook = ClosingProvider.verify_webhook
    cancel_subscription = ClosingProvider.cancel_subscription
    _call, _set = ClosingProvider._call, ClosingProvider._set


def _path(cls):
    return f"{cls.__module__}.{cls.__qualname__}"


@pytest.fixture
def configure(settings):
    base = dict(getattr(settings, "STAPEL_BILLING", {}))

    def apply(**overrides):
        settings.STAPEL_BILLING = {
            **base, "PAYMENT_PROVIDER": _path(ClosingProvider), **overrides,
        }
        billing_settings.reload()

    apply()
    STATE.reset()
    yield apply
    settings.STAPEL_BILLING = base
    billing_settings.reload()


@pytest.fixture
def subscription(user, configure):
    STATE.subscriptions[SUB] = {
        "id": SUB, "status": "active", "cancel_at_period_end": False,
    }
    return Subscription.objects.create(
        user=user, plan="pro", status=SubscriptionStatus.ACTIVE,
        stripe_subscription_id=SUB, stripe_customer_id=CUS,
    )


OWNER_HANDLERS = register_gdpr_owner(OWNER, SUBJECT_TYPES, erase_subject)


def _request_erasure(user):
    """Deliver ``gdpr.erasure.requested``; return the receipts that left."""
    event = types.SimpleNamespace(
        payload={"correlation_id": "corr", "subject_type": "account",
                 "subject_key": str(user.id)},
        event_id="evt",
    )
    from stapel_billing.actions import note_erasure_requested

    note_erasure_requested(event)
    with patch("stapel_core.comm.emit") as emit:
        try:
            OWNER_HANDLERS.handle_erasure_requested(event)
        finally:
            receipts = [c.args[1] for c in emit.call_args_list]
            _request_erasure.receipts = receipts
    return receipts


T0 = datetime(2026, 1, 10, 12, 0, tzinfo=dt_timezone.utc)


def _deliver(name, user, at, **payload):
    """Deliver a closure event to billing's own subscriber."""
    handlers = [
        h for h in action_registry.handlers(name)
        if h.__module__ == "stapel_billing.actions"
    ]
    assert len(handlers) == 1, f"billing does not subscribe to {name}"
    handlers[0](types.SimpleNamespace(
        event_type=name, event_id="evt", timestamp=int(at.timestamp() * 1000),
        payload={"user_id": str(user.id), **payload},
    ))


def _close(user, at=T0):
    _deliver("user.deletion_initiated", user, at, trigger="manual")


def _reopen(user, at=T0 + timedelta(hours=1)):
    _deliver("user.deletion_cancelled", user, at, cancelled_at=at.isoformat())


def _pending():
    from stapel_billing.account_closure import SubscriptionCancelPending

    return SubscriptionCancelPending


@pytest.mark.django_db
class TestErasure:
    def test_the_provider_cancel_comes_before_the_ids_are_blanked(
        self, user, subscription
    ):
        receipts = _request_erasure(user)

        assert STATE.effects == [(SUB, {"status": "canceled"})]
        assert STATE.row_at_cancel == [(SUB, CUS)]
        subscription.refresh_from_db()
        assert (subscription.user_id, subscription.stripe_subscription_id,
                subscription.stripe_customer_id) == (None, "", "")
        assert subscription.status == SubscriptionStatus.CANCELLED
        assert subscription.cancelled_at is not None
        assert [r["counts"]["subscriptions"] for r in receipts] == [1]

    @pytest.mark.parametrize("op", ["fetch", "cancel_now"])
    @pytest.mark.parametrize("fault", ["fail", "timeout"])
    @pytest.mark.parametrize("error", [ConnectionError, ValueError])
    def test_a_failed_cancel_holds_the_erasure_and_the_retry_completes_it(
        self, user, subscription, op, fault, error
    ):
        """``ValueError`` included: core drops one as an unusable key and
        never asks again."""
        Wallet.objects.create(user=user)
        payload = StripeWebhookEvent.objects.create(
            stripe_event_id="evt_1", event_type="invoice.paid",
            payload={"data": {"object": {"customer": CUS}}},
        )
        STATE.faults[op], STATE.error = [fault], error

        with pytest.raises(_pending()) as held:
            _request_erasure(user)

        assert _request_erasure.receipts == []
        assert SUB not in str(held.value) and CUS not in str(held.value)
        assert str(subscription.pk) in str(held.value)
        subscription.refresh_from_db()
        payload.refresh_from_db()
        assert (subscription.user_id, subscription.stripe_subscription_id,
                subscription.stripe_customer_id) == (user.id, SUB, CUS)
        assert payload.payload["data"]["object"]["customer"] == CUS
        assert Wallet.objects.get().user_id == user.id

        receipts = _request_erasure(user)

        assert len(receipts) == 1
        assert STATE.effects == [(SUB, {"status": "canceled"})]
        lost_answer = op == "cancel_now" and fault == "timeout"
        assert len(STATE.ops("cancel_now")) == (
            1 if op == "fetch" or lost_answer else 2
        )
        subscription.refresh_from_db()
        assert subscription.stripe_subscription_id == ""

    def test_several_failures_in_a_row_never_report_done(self, user, subscription):
        STATE.faults["cancel_now"] = ["fail", "fail", "timeout"]
        for _ in range(3):
            with pytest.raises(_pending()):
                _request_erasure(user)
            assert _request_erasure.receipts == []
        assert len(_request_erasure(user)) == 1
        assert STATE.effects == [(SUB, {"status": "canceled"})]

    @pytest.mark.parametrize("obj", [
        {"id": SUB, "status": "canceled"},
        {"id": SUB, "status": "incomplete_expired"},
        None,
    ])
    def test_already_ended_or_unknown_at_the_provider_needs_no_cancel(
        self, user, subscription, obj
    ):
        STATE.subscriptions = {SUB: obj} if obj else {}
        assert len(_request_erasure(user)) == 1
        assert STATE.effects == [] and STATE.ops("cancel_now") == []
        subscription.refresh_from_db()
        assert subscription.stripe_subscription_id == ""
        assert subscription.status == SubscriptionStatus.CANCELLED

    def test_a_locally_cancelled_row_is_still_checked_at_the_provider(
        self, user, subscription
    ):
        Subscription.objects.update(status=SubscriptionStatus.CANCELLED)
        _request_erasure(user)
        assert STATE.effects == [(SUB, {"status": "canceled"})]

    def test_a_subscription_ending_at_its_period_end_is_ended_now(
        self, user, subscription
    ):
        STATE.subscriptions[SUB]["cancel_at_period_end"] = True
        _request_erasure(user)
        assert STATE.effects == [(SUB, {"status": "canceled"})]

    def test_a_repeated_erasure_reaches_the_provider_once(self, user, subscription):
        first, second = _request_erasure(user), _request_erasure(user)
        assert first[0]["counts"]["subscriptions"] == 1
        assert second[0]["counts"]["subscriptions"] == 0
        assert STATE.calls == [("fetch", SUB), ("cancel_now", SUB)]

    @pytest.mark.parametrize("ref", [None, ""])
    def test_no_provider_subscription_no_provider_call(self, user, configure, ref):
        configure(PAYMENT_PROVIDER=None)
        Subscription.objects.create(user=user, plan="pro", stripe_subscription_id=ref)
        assert _request_erasure(user)[0]["counts"]["subscriptions"] == 1
        assert STATE.calls == []
        row = Subscription.objects.get()
        assert row.user_id is None
        assert row.stripe_subscription_id == ref
        assert row.status == SubscriptionStatus.ACTIVE

    def test_a_provider_that_cannot_be_reached_at_all_holds(
        self, user, subscription, configure
    ):
        configure(PAYMENT_PROVIDER=None)
        with pytest.raises(_pending()):
            _request_erasure(user)
        subscription.refresh_from_db()
        assert subscription.stripe_subscription_id == SUB

    def test_an_adapter_without_an_immediate_cancel_holds(
        self, user, subscription, configure
    ):
        configure(PAYMENT_PROVIDER=_path(PeriodEndOnlyProvider))
        with pytest.raises(_pending(), match="ERASURE_SUBSCRIPTION_CANCEL"):
            _request_erasure(user)
        subscription.refresh_from_db()
        assert subscription.stripe_subscription_id == SUB

    def test_a_provider_that_cannot_reread_is_cancelled_unmeasured(
        self, user, subscription, configure
    ):
        configure(PAYMENT_PROVIDER=_path(NoFetchProvider))
        assert len(_request_erasure(user)) == 1
        assert STATE.effects == [(SUB, {"status": "canceled"})]

    def test_the_period_end_setting_turns_the_renewal_off_instead(
        self, user, subscription, configure
    ):
        configure(ERASURE_SUBSCRIPTION_CANCEL="period_end")
        assert len(_request_erasure(user)) == 1
        assert STATE.effects == [(SUB, {"cancel_at_period_end": True})]
        subscription.refresh_from_db()
        assert subscription.cancel_at_period_end is True
        assert subscription.status == SubscriptionStatus.ACTIVE

    @pytest.mark.parametrize("field", ["stripe_subscription_id", "stripe_customer_id"])
    def test_an_id_attached_meanwhile_is_not_blanked(self, user, subscription, field):
        """A checkout can land between the cancel and the blanking."""
        from stapel_billing import account_closure

        real = account_closure.stop_charges_for_erasure

        def then_checkout(key):
            settled = real(key)
            Subscription.objects.update(**{field: "newer"})
            return settled

        with patch.object(
            account_closure, "stop_charges_for_erasure", then_checkout
        ), pytest.raises(_pending()):
            _request_erasure(user)
        assert _request_erasure.receipts == []
        assert Subscription.objects.get().user_id == user.id

    def test_the_in_process_provider_raises_too(self, user, subscription):
        STATE.faults["cancel_now"] = ["fail"]
        with pytest.raises(_pending()):
            BillingGDPRProvider().delete(user.id)
        subscription.refresh_from_db()
        assert subscription.stripe_subscription_id == SUB
        BillingGDPRProvider().delete(user.id)
        assert STATE.effects == [(SUB, {"status": "canceled"})]

    def test_the_failure_reaches_the_bus_as_retriable(self, user, subscription):
        from stapel_core.comm.actions import deliver_to_subscribers

        STATE.faults["cancel_now"] = ["fail"]
        event = types.SimpleNamespace(
            event_type="gdpr.erasure.requested", event_id="evt",
            payload={"correlation_id": "corr", "subject_type": "account",
                     "subject_key": str(user.id)},
        )
        errors = deliver_to_subscribers(
            event, [OWNER_HANDLERS.handle_erasure_requested])
        assert [type(e) for e in errors] == [_pending()]

    def test_the_closure_records_go_with_the_ids(self, user, subscription):
        _close(user)
        _reopen(user)
        _close(user, T0 + timedelta(hours=2))
        assert ProviderGrant.objects.count() > 0
        _request_erasure(user)
        assert not ProviderGrant.objects.filter(scope__startswith="closure_").exists()


PERSON = {"customer_email": "gone@example.com", "customer_name": "Gone Person"}


def _late(kind, user):
    """``(type, object)`` of an event the provider can send after the cancel."""
    metadata = {"user_id": str(user.id)}
    sub = {"object": "subscription", "id": SUB, "customer": CUS, "status": "canceled"}
    invoice = {"object": "invoice", "id": "in_late", "customer": CUS, **PERSON,
               "parent": {"subscription_details": {"subscription": SUB}}}
    charge = {"object": "charge", "id": "ch_late", "customer": CUS,
              "payment_intent": "pi_late", "billing_details": PERSON}
    session = {"object": "checkout.session", "id": "cs_late", "customer": None,
               "client_reference_id": str(user.id), "customer_details": PERSON}
    return {
        "sub_deleted": ("customer.subscription.deleted", sub),
        "sub_updated": ("customer.subscription.updated", sub),
        "sub_live": ("customer.subscription.updated", {**sub, "status": "active"}),
        "sub_metadata_only": ("customer.subscription.created", {
            **sub, "id": "sub_other", "customer": "cus_other", "metadata": metadata}),
        "invoice_updated": ("invoice.updated", invoice),
        "invoice_voided": ("invoice.voided", invoice),
        "invoice_paid": ("invoice.paid", {
            **invoice, "status": "paid", "amount_paid": 1990,
            "billing_reason": "subscription_cycle"}),
        "invoice_succeeded": ("invoice.payment_succeeded", invoice),
        "invoice_failed": ("invoice.payment_failed", invoice),
        "customer_updated": ("customer.updated", {
            "object": "customer", "id": CUS, "email": "gone@example.com"}),
        "customer_deleted": ("customer.deleted", {
            "object": "customer", "id": CUS, "email": "gone@example.com"}),
        "charge_failed": ("charge.failed", charge),
        "charge_refunded": ("charge.refunded", {**charge, "amount_refunded": 1}),
        "intent_canceled": ("payment_intent.canceled", {
            "object": "payment_intent", "id": "pi_late", "customer": CUS}),
        "credit_note": ("credit_note.created", {
            "object": "credit_note", "id": "cn_late", "customer": CUS,
            "invoice": "in_late"}),
        "session_completed": ("checkout.session.completed", {
            **session, "customer": "cus_other", "subscription": "sub_other",
            "mode": "subscription", "payment_status": "paid",
            "metadata": {**metadata, "plan": "pro"}}),
        "session_expired": ("checkout.session.expired", session),
    }[kind]


LATE = [
    "sub_deleted", "sub_updated", "sub_live", "sub_metadata_only",
    "invoice_updated", "invoice_voided", "invoice_paid", "invoice_succeeded",
    "invoice_failed", "customer_updated", "customer_deleted", "charge_failed",
    "charge_refunded", "intent_canceled", "credit_note", "session_completed",
    "session_expired",
]


def _webhook(client, kind, obj, event_id="evt_late"):
    return client.post(
        "/billing/api/v1/webhooks/stripe",
        data=json.dumps({"id": event_id, "type": kind,
                         "created": int(datetime.now().timestamp()),
                         "data": {"object": obj}}),
        content_type="application/json", HTTP_STRIPE_SIGNATURE="sig",
    )


def _rows_naming(*needles):
    """Rows of this app's tables that hold any of *needles*, in any column."""
    from django.apps import apps

    return [
        (model.__name__, needle)
        for model in apps.get_app_config("billing").get_models()
        for row in model.objects.values()
        for needle in needles
        if needle in json.dumps(row, default=str)
    ]


@pytest.mark.django_db
class TestWebhookAfterTheErasure:
    @pytest.mark.parametrize("kind", LATE)
    def test_it_leaves_no_row_naming_the_subject(
        self, client, user, subscription, kind
    ):
        _request_erasure(user)
        event_type, obj = _late(kind, user)

        assert _webhook(client, event_type, obj).status_code == 200

        assert _rows_naming(
            SUB, CUS, str(user.id), "gone@example.com", "Gone Person", "in_late",
            "ch_late", "pi_late", "cs_late", "cn_late", "sub_other", "cus_other",
        ) == []
        assert StripeWebhookEvent.objects.count() == 0

    @pytest.mark.parametrize("kind", LATE)
    def test_the_same_event_of_another_customer_is_stored(
        self, client, user, subscription, kind, django_user_model
    ):
        other = django_user_model.objects.create_user(username="other", password="x")
        _request_erasure(user)
        event_type, obj = _late(kind, other)
        obj = json.loads(json.dumps(obj).replace(SUB, "sub_2").replace(CUS, "cus_2"))
        with patch("stapel_billing.webhooks.get_stripe_handler", return_value=None):
            assert _webhook(client, event_type, obj).json() == {"status": "ok"}
        assert StripeWebhookEvent.objects.get().payload["data"]["object"] == obj

    def test_a_dispute_that_names_only_a_known_charge(self, client, user, subscription):
        _webhook(client, "charge.succeeded", {
            "object": "charge", "id": "ch_1", "customer": CUS, "payment_intent": "pi_1"},
            event_id="evt_before")
        _request_erasure(user)
        for n, ref in enumerate([{"charge": "ch_1"}, {"payment_intent": "pi_1"}]):
            assert _webhook(client, "charge.dispute.created", {
                "object": "dispute", "id": f"dp_{n}",
                "evidence": {"customer_email_address": "gone@example.com"}, **ref,
            }, event_id=f"evt_{n}").json() == {"status": "dropped"}
        assert _rows_naming("ch_1", "pi_1", "dp_", "gone@example.com") == []

    def test_a_dispute_of_a_payment_only_the_ledger_knows(self, client, user, subscription):
        from stapel_billing.models import Transaction, TransactionType

        wallet, _ = Wallet.objects.get_or_create(user=user)
        Transaction.objects.create(
            wallet=wallet, type=TransactionType.CREDIT_PURCHASE, credits_delta=0,
            balance_after=0, metadata={"stripe_invoice_id": "in_1", "paid_by": {"pi_1": 5}})
        _request_erasure(user)
        _webhook(client, "charge.dispute.created",
                 {"object": "dispute", "id": "dp_1", "payment_intent": "pi_1"})
        _webhook(client, "invoice_payment.paid", {
            "object": "invoice_payment", "id": "inpay_1", "invoice": "in_1"}, event_id="evt_2")
        assert StripeWebhookEvent.objects.count() == 0

    def test_stored_events_and_parked_periods_are_erased(self, client, user, subscription):
        from stapel_billing.models import PendingSubscriptionPeriod

        PendingSubscriptionPeriod.objects.create(
            stripe_subscription_id="sub_parked", stripe_customer_id=CUS)
        with patch("stapel_billing.webhooks.get_stripe_handler", return_value=None):
            for n, kind in enumerate(LATE):
                event_type, obj = _late(kind, user)
                _webhook(client, event_type, obj, event_id=f"evt_{n}")
        _request_erasure(user)
        assert _rows_naming(SUB, CUS, str(user.id), "sub_parked", "gone@example.com") == []

    def test_an_event_stored_just_before_the_commit_is_swept(
        self, client, user, subscription, django_capture_on_commit_callbacks
    ):
        from stapel_billing import erased_subjects
        from stapel_billing.tests.lock_order import recorder

        remember = erased_subjects.remember_erased

        def deliver_first(*args):
            assert _webhook(client, *_late("sub_deleted", user)).json() == {"status": "ok"}
            remember(*args)

        # The delivery shares the erasure's transaction here, not in production.
        with django_capture_on_commit_callbacks(execute=True), recorder.expecting():
            with patch.object(erased_subjects, "remember_erased", deliver_first):
                erase_subject("account", str(user.id))
            assert _rows_naming(SUB)
        assert _rows_naming(SUB, CUS) == []

    @pytest.mark.parametrize("fails", [False, True])
    def test_an_erasure_during_the_delivery_removes_what_it_stored(
        self, client, user, subscription, fails
    ):
        from stapel_billing.models import PendingSubscriptionPeriod

        def handler(event):
            erase_subject("account", str(user.id))
            PendingSubscriptionPeriod.objects.create(
                stripe_subscription_id=SUB, stripe_customer_id=CUS)
            if fails:
                raise RuntimeError(f"{SUB} failed")

        def erase_then_fail(log, event):
            handler(event)

        with patch("stapel_billing.views.services.apply_stored_event", erase_then_fail):
            answer = _webhook(client, *_late("sub_deleted", user))
        assert answer.json() == {"status": "dropped"}
        assert _rows_naming(SUB, CUS) == []

    def test_an_erasure_before_the_handler_stops_it(self, client, user, subscription):
        from stapel_billing import services

        event_type, obj = _late("sub_deleted", user)
        log = StripeWebhookEvent.objects.create(
            stripe_event_id="evt_x", event_type=event_type, payload={})
        _request_erasure(user)
        with patch("stapel_billing.webhooks.get_stripe_handler") as handler:
            assert services.apply_stored_event(
                log, {"type": event_type, "data": {"object": obj}}) == services.EVENT_DROPPED
        assert not handler.return_value.called
        assert StripeWebhookEvent.objects.count() == 0

    def test_a_dropped_event_that_still_charges_is_an_error_line(
        self, client, user, subscription, caplog
    ):
        _request_erasure(user)
        caplog.clear()
        with caplog.at_level("INFO", logger="stapel_billing.erased_subjects"):
            _webhook(client, *_late("sub_live", user))
            _webhook(client, *_late("sub_deleted", user), event_id="evt_2")
        lines = [r for r in caplog.records if r.name == "stapel_billing.erased_subjects"]
        assert [r.levelname for r in lines] == ["INFO", "ERROR", "INFO"]
        assert ["evt_" in r.getMessage() for r in lines] == [False, True, False]
        assert not any(x in caplog.text for x in (SUB, CUS, str(user.id)))


def _open_session(user, session_id="cs_open", kind="plan"):
    STATE.sessions[session_id] = "open"
    return ProviderGrant.objects.create(
        provider="local", scope=f"{kind}_checkout_session",
        external_id=f"{user.id}:{session_id}")


@pytest.mark.django_db
class TestOpenCheckoutsOfAnErasedAccount:
    @pytest.mark.parametrize("kind", ["plan", "package"])
    def test_an_open_session_is_expired_before_the_record_goes(self, user, configure, kind):
        _open_session(user, kind=kind)
        assert len(_request_erasure(user)) == 1
        assert STATE.sessions == {"cs_open": "expired"}
        assert _rows_naming("cs_open", str(user.id)) == []

    @pytest.mark.parametrize("fault", ["fail", "timeout"])
    def test_a_failed_expiry_holds_the_erasure_but_not_the_cancel(
        self, user, subscription, fault
    ):
        _open_session(user)
        STATE.faults["expire"] = [fault]
        with pytest.raises(_pending(), match="checkout expiry.*ConnectionError"):
            _request_erasure(user)
        assert STATE.subscriptions[SUB]["status"] == "canceled"
        subscription.refresh_from_db()
        assert subscription.stripe_subscription_id == SUB
        assert _rows_naming("cs_open")
        assert len(_request_erasure(user)) == 1
        assert STATE.sessions == {"cs_open": "expired"}

    def test_a_failed_cancel_does_not_keep_the_session_open(self, user, subscription):
        _open_session(user)
        STATE.faults["fetch"] = ["fail"]
        with pytest.raises(_pending()):
            _request_erasure(user)
        assert STATE.sessions == {"cs_open": "expired"}

    def test_a_session_being_paid_is_ended_after_its_event(self, client, user, configure):
        plan = get_plan("pro")
        _open_session(user, "cs_paid")
        STATE.sessions["cs_paid"] = "complete"
        with pytest.raises(_pending()):
            _request_erasure(user)
        STATE.subscriptions["sub_late"] = {
            "id": "sub_late", "status": "active", "cancel_at_period_end": False}
        assert _webhook(client, "checkout.session.completed", {
            "object": "checkout.session", "id": "cs_paid", "customer": "cus_late",
            "subscription": "sub_late", "mode": "subscription", "payment_status": "paid",
            "currency": plan.currency.lower(), "amount_total": plan.price_cents,
            "client_reference_id": str(user.id),
            "metadata": {"user_id": str(user.id), "plan": "pro"},
        }).json() == {"status": "ok"}
        assert len(_request_erasure(user)) == 1
        assert STATE.subscriptions["sub_late"]["status"] == "canceled"
        assert _rows_naming("cs_paid", "sub_late", "cus_late", str(user.id)) == []

    def test_a_session_opened_meanwhile_holds_the_erasure(self, user, subscription):
        from stapel_billing import erased_subjects

        remember = erased_subjects.remember_erased

        def open_first(*args):
            _open_session(user, "cs_newer")
            remember(*args)

        with patch.object(erased_subjects, "remember_erased", open_first):
            with pytest.raises(_pending()):
                _request_erasure(user)
        assert _request_erasure.receipts == []

    def test_a_missing_session_counts_only_beside_its_customer(self, user, subscription):
        _open_session(user)
        STATE.sessions.clear()
        STATE.customers.clear()
        with pytest.raises(_pending()):
            _request_erasure(user)
        STATE.customers.add(CUS)
        assert len(_request_erasure(user)) == 1

    def test_a_package_checkout_is_recorded_and_forgotten_when_paid(
        self, client, user, configure
    ):
        from stapel_billing import services
        from stapel_billing.catalog import CREDIT_PACKAGES

        package = CREDIT_PACKAGES[0].slug
        with patch.object(ClosingProvider, "create_checkout_session",
                          return_value=("https://pay", "cs_pack")):
            services.create_checkout_session(
                user=user, package=package, plan=None, success_url="s", cancel_url="c")
        rows = ProviderGrant.objects.filter(scope="package_checkout_session")
        assert rows.get().external_id == f"{user.id}:cs_pack"
        with patch.object(services, "_apply_checkout_completed"):
            _webhook(client, "checkout.session.completed", {
                "object": "checkout.session", "id": "cs_pack",
                "metadata": {"user_id": str(user.id), "package": package}})
        assert not rows.exists()

    def test_an_abandoned_package_session_is_dropped_after_its_lifetime(self, user, configure):
        from stapel_billing import services

        old, new = _open_session(user, "cs_old", "package"), _open_session(user, "cs_new", "package")
        ProviderGrant.objects.filter(pk=old.pk).update(
            created_at=old.created_at - timedelta(days=2))
        STATE.sessions["cs_old"] = "expired"
        assert services._drop_abandoned_plan_checkout_rows() == 1
        assert ProviderGrant.objects.get(scope="package_checkout_session").pk == new.pk


@pytest.mark.django_db
class TestABareAdapter:
    """An optional method nobody implemented is never a success."""

    @pytest.fixture(autouse=True)
    def bare(self, configure):
        configure(PAYMENT_PROVIDER=_path(BareProvider))

    @pytest.mark.parametrize("method", [
        "cancel_subscription_now", "resume_subscription", "fetch_subscription",
        "customer_exists", "expire_checkout_session", "checkout_session_state"])
    def test_every_optional_answer_is_not_implemented(self, method):
        with pytest.raises(NotImplementedError):
            getattr(BareProvider(), method)("ref_1")

    def test_an_open_session_holds_the_erasure(self, user):
        _open_session(user)
        with pytest.raises(_pending()):
            _request_erasure(user)
        assert _rows_naming("cs_open")

    def test_the_immediate_cancel_holds_the_erasure(self, user, subscription):
        with pytest.raises(_pending()):
            _request_erasure(user)
        subscription.refresh_from_db()
        assert subscription.stripe_subscription_id == SUB

    def test_the_resume_is_held_and_the_record_kept(self, user, subscription):
        _close(user)
        with pytest.raises(_pending()):
            _reopen(user)
        subscription.refresh_from_db()
        assert subscription.cancel_at_period_end is True
        assert ProviderGrant.objects.filter(scope="closure_renewal_off").exists()

    def test_a_local_flag_alone_does_not_end_the_erasure_of_a_subscription(
        self, user, subscription, configure
    ):
        """The row says "ending", nothing at the provider was read."""
        configure(PAYMENT_PROVIDER=_path(BareProvider),
                  ERASURE_SUBSCRIPTION_CANCEL="period_end")
        Subscription.objects.filter(pk=subscription.pk).update(cancel_at_period_end=True)
        _request_erasure(user)
        assert STATE.subscriptions[SUB]["cancel_at_period_end"] is True


@pytest.mark.django_db
class TestTheOperatorsRelease:
    @pytest.mark.parametrize("flags", [{}, {"expire": True}])
    def test_the_open_session_of_an_active_account_is_not_touched(
        self, user, configure, flags
    ):
        from django.core.management.base import CommandError

        row = _open_session(user)
        with pytest.raises(CommandError):
            call_command("billing_release_erasure", str(row.pk), actor="7",
                         reason="a mistyped key", stdout=StringIO(), **flags)
        assert STATE.calls == [] and STATE.sessions == {"cs_open": "open"}
        assert not ErasureRelease.objects.exists()

    @pytest.fixture
    def denied(self, subscription):
        """The provider knows neither the subscription nor the customer."""
        STATE.subscriptions.clear()
        STATE.customers.clear()
        return subscription

    @pytest.fixture
    def waiting(self, user, denied):
        with pytest.raises(_pending()):
            _request_erasure(user)
        STATE.calls.clear()
        return denied

    def _release(self, row, actor="7", reason="right key; test data was purged", **flags):
        out = StringIO()
        try:
            call_command("billing_release_erasure", str(row), actor=actor,
                         reason=reason, stdout=out, **flags)
        finally:
            self.out = out.getvalue()
            for ref in (SUB, CUS, "cs_open", "@"):
                assert ref not in self.out
            print(self.out)
        return self.out

    def test_a_held_erasure_completes_after_a_recorded_release(self, user, denied, caplog):
        with pytest.raises(_pending()) as held:
            _request_erasure(user)
        assert f"billing_release_erasure {denied.pk}" in str(held.value)
        assert self._release(denied.pk).splitlines() == [
            f"row: {denied.pk} (subscription)",
            f"owner: subscription row {denied.pk} (active); an erasure is waiting",
            "provider: knows neither the object nor, as far as can be read, its customer",
            "about to: record that it need not wait for this row; nothing is sent to "
            "the provider",
            f"done: release, audit record {ErasureRelease.objects.get().pk}",
        ]
        assert "done before: release" in self._release(denied.pk)
        assert {op for op, _ in STATE.calls} == {"fetch", "customer"}

        assert len(_request_erasure(user)) == 1
        record = ErasureRelease.objects.get()
        assert (record.row_id, record.actor) == (denied.pk, "7")
        assert record.reason and record.created_at
        assert _rows_naming(SUB, CUS, str(user.id)) == []

    def test_it_covers_the_released_object_only(self, user, waiting, denied):
        self._release(denied.pk)
        Subscription.objects.filter(pk=denied.pk).update(stripe_subscription_id="sub_2")
        with pytest.raises(_pending()):
            _request_erasure(user)

    @pytest.mark.parametrize("known", ["subscription", "customer", "unreachable"])
    def test_it_is_refused_while_the_provider_says_anything_else(
        self, waiting, denied, known
    ):
        from django.core.management.base import CommandError

        if known == "subscription":
            STATE.subscriptions[SUB] = {"id": SUB, "status": "active"}
        elif known == "customer":
            STATE.customers.add(CUS)
        else:
            STATE.faults["fetch"] = ["fail"]
        with pytest.raises(CommandError):
            self._release(denied.pk)
        assert "about to: do nothing" in self.out
        assert not ErasureRelease.objects.exists()

    @pytest.mark.parametrize("fields", [
        {"actor": "a@example.com"}, {"actor": " "}, {"reason": " "},
        {"reason": "ask a@example.com"}])
    def test_it_needs_an_actor_and_a_reason_without_an_address(
        self, waiting, denied, fields
    ):
        from django.core.management.base import CommandError

        with pytest.raises(CommandError):
            self._release(denied.pk, **fields)
        assert not ErasureRelease.objects.exists()

    def test_an_unknown_row_is_refused(self, configure):
        from django.core.management.base import CommandError

        with pytest.raises(CommandError):
            self._release("7f1d0c52-0000-4000-8000-000000000000")

    def test_a_checkout_session_is_released_too(self, user, configure):
        row = _open_session(user)
        STATE.sessions.clear()
        with pytest.raises(_pending()):
            _request_erasure(user)
        STATE.calls.clear()
        self._release(row.pk)
        assert STATE.calls == [("state", "cs_open")]
        assert len(_request_erasure(user)) == 1

    @pytest.fixture
    def stuck(self, user, configure):
        """An open session whose expiry failed."""
        row = _open_session(user)
        STATE.faults["expire"] = ["fail"]
        with pytest.raises(_pending()):
            _request_erasure(user)
        STATE.calls.clear()
        return row

    def test_an_open_session_is_only_read_without_the_flag(self, user, stuck):
        from django.core.management.base import CommandError

        with pytest.raises(CommandError, match="--expire"):
            self._release(stuck.pk)
        assert "about to: do nothing" in self.out
        assert STATE.calls == [("state", "cs_open")]
        assert STATE.sessions == {"cs_open": "open"}
        assert not ErasureRelease.objects.exists()

    def test_the_flag_expires_an_open_session_and_records_it(self, user, stuck):
        out = self._release(stuck.pk, expire=True)
        assert out.splitlines()[1:4] == [
            "owner: no subscription row; an erasure is waiting",
            "provider: says the session is open and can be paid",
            "about to: expire this checkout session at the provider and record it",
        ]
        assert STATE.sessions == {"cs_open": "expired"}
        assert ErasureRelease.objects.get().action == "expire"
        assert len(_request_erasure(user)) == 1

    def test_an_expiry_that_fails_records_nothing(self, stuck):
        from django.core.management.base import CommandError

        STATE.faults["expire"] = ["fail"]
        with pytest.raises(CommandError):
            self._release(stuck.pk, expire=True)
        assert not ErasureRelease.objects.exists()

    @pytest.mark.parametrize("state", ["complete", "expired"])
    @pytest.mark.parametrize("expire", [False, True])
    def test_a_paid_or_expired_session_is_left_alone(self, stuck, state, expire):
        from django.core.management.base import CommandError

        STATE.sessions["cs_open"] = state
        with pytest.raises(CommandError):
            self._release(stuck.pk, expire=expire)
        assert STATE.calls == [("state", "cs_open")]
        assert not ErasureRelease.objects.exists()

    def test_the_flag_does_not_release_a_missing_session(self, stuck):
        from django.core.management.base import CommandError

        STATE.sessions.clear()
        with pytest.raises(CommandError, match="leave out --expire"):
            self._release(stuck.pk, expire=True)
        assert not ErasureRelease.objects.exists()

    def test_the_flag_is_not_for_a_subscription(self, waiting):
        from django.core.management.base import CommandError

        with pytest.raises(CommandError, match="checkout sessions"):
            self._release(waiting.pk, expire=True)
        assert STATE.calls == []

    def test_the_subscription_of_an_active_account_is_not_even_read(self, denied):
        from django.core.management.base import CommandError

        with pytest.raises(CommandError):
            self._release(denied.pk)
        assert "active: no erasure or closure is waiting" in self.out
        assert STATE.calls == []

    def test_a_reopened_account_is_active_again(self, user, subscription):
        from django.core.management.base import CommandError

        _close(user)
        with pytest.raises(CommandError, match="provider can read"):
            self._release(subscription.pk)
        _reopen(user)
        STATE.calls.clear()
        with pytest.raises(CommandError):
            self._release(subscription.pk)
        assert STATE.calls == []

    @pytest.mark.parametrize("held", ["session", "subscription", "resume"])
    def test_a_bare_adapter_is_released_by_the_operator_only(
        self, user, subscription, configure, held
    ):
        configure(PAYMENT_PROVIDER=_path(BareProvider))
        step, row = _request_erasure, subscription
        if held == "session":
            Subscription.objects.filter(pk=subscription.pk).update(stripe_subscription_id=None)
            row = _open_session(user)
        elif held == "resume":
            _close(user)
            step = _reopen
        with pytest.raises(_pending(), match="billing_release_erasure"):
            step(user)
        with pytest.raises(_pending()):
            step(user)
        self._release(row.pk)
        step(user)
        assert not ProviderGrant.objects.filter(scope="closure_renewal_off").exists()

    def test_an_expiry_is_no_release(self, user, stuck):
        """The provider then denies the session and the customer: it waits."""
        self._release(stuck.pk, expire=True)
        STATE.sessions.clear()
        STATE.customers.clear()
        with pytest.raises(_pending()):
            _request_erasure(user)

    def test_a_release_ends_with_an_adapter_that_can_read(
        self, user, subscription, configure
    ):
        configure(PAYMENT_PROVIDER=_path(BareProvider))
        _close(user)
        with pytest.raises(_pending()):
            _reopen(user)
        self._release(subscription.pk)
        configure(PAYMENT_PROVIDER=_path(PeriodEndOnlyProvider))
        with pytest.raises(_pending(), match="resume it at the provider"):
            _reopen(user)

    def test_a_closure_that_waits_is_released_too(self, user, denied):
        with pytest.raises(_pending()):
            _close(user)
        assert "its closure has started" in self._release(denied.pk)
        _close(user)

    def test_the_request_is_noted_before_core_s_handler(self):
        for name in ("gdpr.erasure.requested", "user.deleted"):
            order = [
                h.__name__ for h in action_registry.handlers(name)
                if h.__module__ == "stapel_billing.actions"
                or getattr(h, "stapel_gdpr_owner", None) == OWNER
            ]
            assert order[0] == "note_erasure_requested" and len(order) > 1

    def test_the_note_names_nobody_and_leaves_with_the_erasure(self, user, waiting):
        note = ProviderGrant.objects.get(scope="erasure_waiting")
        assert str(user.id) not in note.external_id
        STATE.customers.add(CUS)
        _request_erasure(user)
        assert not ProviderGrant.objects.filter(scope="erasure_waiting").exists()

    def test_an_adapter_that_cannot_read_a_customer_waits(self, user, subscription):
        STATE.subscriptions.clear()
        with patch.object(ClosingProvider, "customer_exists", PaymentProvider.customer_exists):
            with pytest.raises(_pending()):
                _request_erasure(user)


@pytest.mark.django_db
class TestTheDigestSalt:
    def test_a_rotated_secret_key_forgets_nothing(self, client, user, subscription, settings):
        _request_erasure(user)
        settings.SECRET_KEY = "rotated-" + "k" * 60
        assert _webhook(client, *_late("sub_deleted", user)).json() == {"status": "dropped"}
        assert _rows_naming(SUB, CUS) == []

    def test_there_is_none_until_the_first_erasure(self, client, user, subscription):
        _webhook(client, "customer.updated", {"object": "customer", "id": CUS})
        assert not ErasureSalt.objects.exists()
        _request_erasure(user)
        salt = ErasureSalt.objects.get(pk=1).salt
        assert len(salt) == 64
        _request_erasure(user)
        assert ErasureSalt.objects.get().salt == salt

    def test_a_lost_salt_stops_the_webhook_and_the_erasure(
        self, client, user, subscription, django_user_model
    ):
        from stapel_billing.erased_subjects import ErasureSaltMissing

        _request_erasure(user)
        salt = ErasureSalt.objects.get()
        ErasureSalt.objects.all().delete()
        other = django_user_model.objects.create_user(username="other", password="x")
        client.raise_request_exception = False
        assert _webhook(client, *_late("sub_deleted", user)).status_code == 500
        with pytest.raises(ErasureSaltMissing):
            _request_erasure(other)
        assert StripeWebhookEvent.objects.count() == 0
        assert not ErasureSalt.objects.exists()
        salt.save()
        assert _webhook(client, *_late("sub_deleted", user)).json() == {"status": "dropped"}

    def test_one_account_id_has_one_digest(self, client, user, subscription):
        _request_erasure(user)
        event_type, obj = _late("sub_metadata_only", user)
        obj["metadata"] = {"user_id": str(user.id).upper()}
        with patch("stapel_billing.erased_subjects._user_exists", return_value=True):
            assert _webhook(client, event_type, obj).json() == {"status": "dropped"}


@pytest.mark.django_db
class TestWebhookOfAnOwnerWeDoNotKnow:
    @pytest.fixture(autouse=True)
    def provider(self, configure):
        configure()

    NOBODY = "7f1d0c52-0000-4000-8000-000000000000"

    @pytest.mark.parametrize("named", [NOBODY, "not-an-account"])
    @pytest.mark.parametrize("event_type,obj", [
        ("customer.subscription.created", {"object": "subscription", "status": "active"}),
        ("checkout.session.completed", {"object": "checkout.session", "mode": "payment"}),
        ("payment_intent.succeeded", {"object": "payment_intent"}),
    ])
    def test_nothing_is_stored(self, client, event_type, obj, named):
        obj = {**obj, "id": "obj_1", "customer": "cus_n", "metadata": {"user_id": named}}
        with patch("stapel_core.observability.metrics.counter") as counter:
            assert _webhook(client, event_type, obj).json() == {"status": "dropped"}
        assert [(c.args, c.kwargs["labels"]) for c in counter.call_args_list
                if "dropped" in c.args[0]] == [
            (("billing_webhook_events_dropped_total",), {"why": "unknown"})]
        assert _rows_naming(named, "obj_1", "cus_n") == []

    def test_a_merged_account_s_id_on_a_subscription_that_lives_on(
        self, client, user, subscription
    ):
        event_type, obj = _late("sub_updated", types.SimpleNamespace(id=self.NOBODY))
        obj = {**obj, "status": "active", "metadata": {"user_id": self.NOBODY}}
        assert _webhook(client, event_type, obj).json() == {"status": "ok"}
        assert StripeWebhookEvent.objects.count() == 1

    def test_a_merged_account_s_id_on_a_payment_of_the_survivor(self, client, user):
        from stapel_billing.models import Transaction, TransactionType

        wallet, _ = Wallet.objects.get_or_create(user=user)
        Transaction.objects.create(
            wallet=wallet, type=TransactionType.CREDIT_PURCHASE, credits_delta=0,
            balance_after=0, metadata={"stripe_payment_intent": "pi_m"})
        assert _webhook(client, "payment_intent.succeeded", {
            "object": "payment_intent", "id": "pi_x", "payment_intent": "pi_m",
            "metadata": {"user_id": self.NOBODY}}).json() == {"status": "ok"}

    @pytest.mark.parametrize("metadata", ["names the user", "names nobody"])
    def test_a_new_customer_s_subscription_may_come_before_the_checkout(
        self, client, user, metadata
    ):
        from stapel_billing.models import PendingSubscriptionPeriod

        plan = get_plan("pro")
        end = int((datetime.now() + timedelta(days=30)).timestamp())
        named = {"user_id": str(user.id)} if metadata == "names the user" else {}
        assert _webhook(client, "customer.subscription.created", {
            "object": "subscription", "id": "sub_new", "customer": "cus_new",
            "status": "active", "current_period_end": end, "metadata": named,
        }).json() == {"status": "ok"}
        assert PendingSubscriptionPeriod.objects.filter(
            stripe_subscription_id="sub_new").exists()

        assert _webhook(client, "checkout.session.completed", {
            "object": "checkout.session", "id": "cs_new", "customer": "cus_new",
            "subscription": "sub_new", "mode": "subscription", "payment_status": "paid",
            "client_reference_id": str(user.id), "currency": plan.currency.lower(),
            "amount_total": plan.price_cents,
            "metadata": {"user_id": str(user.id), "plan": "pro"},
        }, event_id="evt_2").json() == {"status": "ok"}
        sub = Subscription.objects.get(user=user)
        assert sub.stripe_subscription_id == "sub_new"
        assert int(sub.current_period_end.timestamp()) == end
        assert not PendingSubscriptionPeriod.objects.exists()


@pytest.mark.django_db
class TestClosureStarted:
    def test_the_renewal_is_turned_off_at_the_period_end(self, user, subscription):
        _close(user)
        assert STATE.effects == [(SUB, {"cancel_at_period_end": True})]
        subscription.refresh_from_db()
        assert subscription.cancel_at_period_end is True
        assert subscription.status == SubscriptionStatus.ACTIVE
        assert subscription.stripe_subscription_id == SUB

    def test_a_repeated_event_has_no_second_effect(self, user, subscription):
        _close(user)
        _close(user)
        assert STATE.ops("cancel_at_period_end") == [SUB]

    @pytest.mark.parametrize("fault", ["fail", "timeout"])
    def test_a_failure_is_raised_and_retried(self, user, subscription, fault):
        STATE.faults["cancel_at_period_end"] = [fault]
        with pytest.raises(_pending()):
            _close(user)
        subscription.refresh_from_db()
        assert subscription.cancel_at_period_end is False
        _close(user)
        assert STATE.effects == [(SUB, {"cancel_at_period_end": True})]

    def test_a_provider_that_cannot_reread_is_asked_once(
        self, user, subscription, configure
    ):
        configure(PAYMENT_PROVIDER=_path(NoFetchProvider))
        _close(user)
        _close(user)
        assert STATE.effects == [(SUB, {"cancel_at_period_end": True})]
        _reopen(user)
        assert STATE.subscriptions[SUB]["cancel_at_period_end"] is False

    def test_the_customer_s_own_end_of_renewal_survives_unread_too(
        self, user, subscription, configure
    ):
        configure(PAYMENT_PROVIDER=_path(NoFetchProvider))
        STATE.subscriptions[SUB]["cancel_at_period_end"] = True
        Subscription.objects.filter(pk=subscription.pk).update(cancel_at_period_end=True)
        _close(user)
        _reopen(user)
        assert STATE.ops("resume") == []
        assert STATE.subscriptions[SUB]["cancel_at_period_end"] is True

    def test_no_provider_subscription_no_provider_call(self, user, configure):
        Subscription.objects.create(user=user, plan="pro")
        _close(user)
        _reopen(user)
        assert STATE.calls == [] and ProviderGrant.objects.count() == 0

    def test_the_immediate_setting_ends_it_now(self, user, subscription, configure):
        configure(CLOSURE_SUBSCRIPTION_CANCEL="immediate")
        _close(user)
        assert STATE.effects == [(SUB, {"status": "canceled"})]
        subscription.refresh_from_db()
        assert subscription.status == SubscriptionStatus.CANCELLED


@pytest.mark.django_db
class TestClosureCancelled:
    def test_the_subscription_renews_again(self, user, subscription):
        _close(user)
        _reopen(user)
        assert STATE.subscriptions[SUB]["cancel_at_period_end"] is False
        subscription.refresh_from_db()
        assert subscription.cancel_at_period_end is False
        assert subscription.cancelled_at is None

    def test_a_cancel_the_customer_made_before_is_kept(self, user, subscription):
        STATE.subscriptions[SUB]["cancel_at_period_end"] = True
        _close(user)
        _reopen(user)
        assert STATE.effects == [] and STATE.ops("resume") == []

    def test_a_cancel_made_between_two_closures_is_kept(self, user, subscription):
        _close(user)
        _reopen(user)
        STATE.subscriptions[SUB]["cancel_at_period_end"] = True
        _close(user, T0 + timedelta(days=1))
        _reopen(user, T0 + timedelta(days=2))
        assert STATE.ops("resume") == [SUB]
        assert STATE.subscriptions[SUB]["cancel_at_period_end"] is True

    def test_a_repeated_event_resumes_once(self, user, subscription):
        _close(user)
        _reopen(user)
        _reopen(user)
        assert STATE.ops("resume") == [SUB]

    @pytest.mark.parametrize("fault", ["fail", "timeout"])
    def test_a_failed_resume_is_raised_and_retried(self, user, subscription, fault):
        _close(user)
        STATE.faults["resume"] = [fault]
        with pytest.raises(_pending()):
            _reopen(user)
        _reopen(user)
        assert STATE.effects[1:] == [(SUB, {"cancel_at_period_end": False})]
        subscription.refresh_from_db()
        assert subscription.cancel_at_period_end is False

    @pytest.mark.parametrize("obj", [None, {"id": SUB, "status": "canceled"}])
    def test_an_ended_subscription_cannot_be_resumed(self, user, subscription, obj):
        _close(user)
        STATE.subscriptions = {SUB: obj} if obj else {}
        _reopen(user)
        assert STATE.ops("resume") == []

    def test_an_adapter_without_resume_waits_until_it_renews_again(
        self, user, subscription, configure, caplog
    ):
        configure(PAYMENT_PROVIDER=_path(PeriodEndOnlyProvider))
        _close(user)
        with pytest.raises(_pending()):
            _reopen(user)
        assert "cannot resume" in caplog.text
        subscription.refresh_from_db()
        assert subscription.cancel_at_period_end is True
        STATE.subscriptions[SUB]["cancel_at_period_end"] = False  # by hand, at the provider
        _reopen(user)
        subscription.refresh_from_db()
        assert subscription.cancel_at_period_end is False

    def test_a_closure_event_older_than_its_cancellation_does_nothing(
        self, user, subscription
    ):
        """The first delivery failed and is retried after the reopening."""
        STATE.faults["cancel_at_period_end"] = ["fail"]
        with pytest.raises(_pending()):
            _close(user)
        _reopen(user)
        _close(user)
        assert STATE.effects == []

    def test_a_cancellation_handled_before_the_cancel_lands_wins(
        self, user, subscription, monkeypatch
    ):
        real = ClosingProvider.cancel_subscription

        def cancel(provider, ref):
            _reopen(user)
            return real(provider, ref)

        monkeypatch.setattr(ClosingProvider, "cancel_subscription", cancel)
        _close(user)
        assert STATE.subscriptions[SUB]["cancel_at_period_end"] is False

    def test_one_handled_before_the_answer_goes_to_a_person(
        self, user, subscription, caplog
    ):
        def reopened():
            STATE.on_cancel = None
            _reopen(user)

        STATE.on_cancel = reopened
        _close(user)
        assert STATE.ops("resume") == [] and "is not known" in caplog.text
        assert not ProviderGrant.objects.filter(scope__startswith="closure_renewal").exists()

    def test_a_second_closure_works_like_the_first(self, user, subscription):
        _close(user)
        _reopen(user)
        _close(user, T0 + timedelta(days=1))
        assert STATE.subscriptions[SUB]["cancel_at_period_end"] is True
        _reopen(user, T0 + timedelta(days=2))
        assert STATE.subscriptions[SUB]["cancel_at_period_end"] is False


@pytest.mark.django_db
class TestAudit:
    def _run(self):
        out = StringIO()
        call_command("billing_audit_closed_accounts", stdout=out)
        return out.getvalue()

    def _user(self, django_user_model, name, **fields):
        return django_user_model.objects.create_user(
            username=name, email=f"{name}@example.com", password="x", **fields)

    def test_live_unjudgeable_and_settled_rows_are_told_apart(
        self, django_user_model, configure
    ):
        gone = {"user": None, "user_pseudonym": "erased:x"}
        closed = self._user(django_user_model, "closed", is_active=False)
        live = [
            Subscription.objects.create(
                user=closed, plan="pro", stripe_subscription_id="sub_a",
                stripe_customer_id="cus_a"),
            Subscription.objects.create(plan="pro", stripe_subscription_id="sub_b"),
        ]
        blind = [
            Subscription.objects.create(
                **gone, plan="pro", stripe_subscription_id="", stripe_customer_id=""),
            Subscription.objects.create(
                **gone, stripe_subscription_id="", last_provider_event_at=T0),
        ]
        settled = [
            Subscription.objects.create(
                **gone, plan="pro", stripe_subscription_id="",
                status=SubscriptionStatus.CANCELLED),
            Subscription.objects.create(
                **gone, plan="pro", stripe_subscription_id="",
                cancel_at_period_end=True),
            Subscription.objects.create(**gone, stripe_subscription_id=""),
            Subscription.objects.create(**gone, plan="pro"),
        ]
        active = Subscription.objects.create(
            user=self._user(django_user_model, "active"), plan="pro",
            stripe_subscription_id="sub_c")
        before = list(Subscription.objects.order_by("pk").values())

        out = self._run()

        assert "looks live: 2" in out
        assert "cannot be judged: 2" in out
        assert "ended: 1" in out
        assert "renewal off: 1" in out
        assert "no provider subscription recorded: 2" in out
        live_part, blind_part = out.split("cannot be judged")
        assert all(str(row.pk) in live_part for row in live)
        assert all(str(row.pk) in blind_part for row in blind)
        assert not any(str(row.pk) in out for row in [*settled, active])
        for private in ("sub_a", "sub_b", "cus_a", "example.com", "erased:x"):
            assert private not in out
        assert STATE.calls == []
        assert list(Subscription.objects.order_by("pk").values()) == before

    def test_an_erasure_made_here_is_not_unjudgeable(self, user, subscription):
        _request_erasure(user)
        out = self._run()
        assert "cannot be judged: 0" in out and "ended: 1" in out

    def test_a_held_erasure_looks_live(self, user, subscription):
        type(user).objects.filter(pk=user.pk).update(is_active=False)
        STATE.faults["cancel_now"] = ["fail"]
        with pytest.raises(_pending()):
            _request_erasure(user)
        assert "looks live: 1" in self._run()


class TestSettings:
    def test_defaults(self):
        from stapel_billing.conf import DEFAULTS

        assert DEFAULTS["CLOSURE_SUBSCRIPTION_CANCEL"] == "period_end"
        assert DEFAULTS["ERASURE_SUBSCRIPTION_CANCEL"] == "immediate"

    def test_an_unknown_value_is_an_error_and_reads_as_the_default(self, configure):
        from stapel_billing.checks import check_closure_cancel_settings
        from stapel_billing.conf import subscription_cancel_timing

        assert check_closure_cancel_settings(None) == []
        configure(ERASURE_SUBSCRIPTION_CANCEL="never")
        assert [e.id for e in check_closure_cancel_settings(None)] == [
            "stapel_billing.E116"]
        assert subscription_cancel_timing("ERASURE_SUBSCRIPTION_CANCEL") == "immediate"


class TestStripeOverTheWire:
    """The Stripe adapter through the real SDK, on a recording HTTP client."""

    @pytest.fixture
    def wire(self, monkeypatch):
        import stripe

        class Client(stripe.HTTPClient):
            name = "recording"

            def __init__(self):
                super().__init__()
                self.requests, self.answers = [], []

            def request_with_retries(self, method, url, headers, post_data=None, **kw):
                self.requests.append((method, url, post_data, dict(headers)))
                answer = self.answers.pop(0)
                if isinstance(answer, Exception):
                    raise answer
                status, body = answer
                return json.dumps(body), status, {}

        client = Client()
        monkeypatch.setattr(stripe, "default_http_client", client)
        monkeypatch.setattr(stripe, "api_key", None)
        return client

    @pytest.fixture
    def adapter(self, wire, settings, monkeypatch):
        from stapel_billing.providers.stripe import StripeProvider

        monkeypatch.setattr(
            StripeProvider, "api_key", property(lambda self: "sk_test_wire"))
        return StripeProvider()

    CUSTOMER = (200, {"id": CUS, "object": "customer", "email": "a@example.com"})
    #: The shape of ``Stripe.DeletedCustomer`` in the provider's typed SDK.
    DELETED_CUSTOMER = (200, {"id": CUS, "object": "customer", "deleted": True})
    GONE = (404, {"error": {"type": "invalid_request_error",
                            "code": "resource_missing", "message": "No such subscription"}})

    def test_the_immediate_cancel_is_a_delete(self, wire, adapter):
        wire.answers = [(200, {"id": SUB, "object": "subscription", "status": "canceled"})]
        assert adapter.cancel_subscription_now(SUB) is None
        method, url, _, _ = wire.requests[0]
        assert method == "delete" and url.endswith(f"/v1/subscriptions/{SUB}")

    def test_an_already_cancelled_subscription_is_done(self, wire, adapter):
        wire.answers = [self.GONE]
        assert adapter.cancel_subscription_now(SUB) is None

    def test_a_timeout_then_a_repeat_is_done(self, wire, adapter):
        import stripe

        wire.answers = [stripe.APIConnectionError("read timed out"), self.GONE]
        with pytest.raises(stripe.APIConnectionError):
            adapter.cancel_subscription_now(SUB)
        assert adapter.cancel_subscription_now(SUB) is None

    @pytest.mark.parametrize("status", [400, 401, 403, 429, 500])
    def test_any_other_answer_raises(self, wire, adapter, status):
        wire.answers = [(status, {"error": {"message": "no"}})]
        with pytest.raises(Exception):
            adapter.cancel_subscription_now(SUB)

    NOT_MEASURED = {
        "authentication": (401, {"error": {"type": "invalid_request_error",
                                           "message": "Invalid API Key provided"}}),
        "permission": (403, {"error": {"type": "invalid_request_error",
                                       "message": "The provided key does not have access"}}),
        "bare 404": (404, {"error": {"type": "invalid_request_error",
                                     "message": "Unrecognized request URL"}}),
        "other mode": (404, {"error": {
            "type": "invalid_request_error", "code": "resource_missing",
            "message": "No such subscription: 'sub_x'; a similar object exists in "
                       "live mode, but a test mode key was used to make this request."}}),
    }
    LIVE = {"id": SUB, "object": "subscription", "status": "active",
            "cancel_at_period_end": False}

    @pytest.fixture
    def stripe_row(self, wire, adapter, user, configure):
        from stapel_billing.providers.stripe import StripeProvider

        configure(PAYMENT_PROVIDER=_path(StripeProvider),
                  STRIPE_LOOKUP_USES_SDK_HTTP_CLIENT=True)
        return Subscription.objects.create(
            user=user, plan="pro", stripe_subscription_id=SUB, stripe_customer_id=CUS)

    @pytest.mark.django_db
    @pytest.mark.parametrize("answer", NOT_MEASURED)
    @pytest.mark.parametrize("at", ["read", "cancel"])
    def test_an_erasure_is_held_when_the_provider_did_not_answer_for_it(
        self, wire, user, stripe_row, answer, at
    ):
        refusal = self.NOT_MEASURED[answer]
        wire.answers = [refusal] if at == "read" else [(200, self.LIVE), refusal]
        with pytest.raises(_pending()):
            _request_erasure(user)
        assert _request_erasure.receipts == []
        stripe_row.refresh_from_db()
        assert stripe_row.stripe_subscription_id == SUB

        wire.answers = [self.GONE, self.CUSTOMER]
        assert len(_request_erasure(user)) == 1

    @pytest.mark.django_db
    @pytest.mark.parametrize("answer", NOT_MEASURED)
    @pytest.mark.parametrize("at", ["read", "write"])
    def test_closure_and_reopening_are_held_too(
        self, wire, user, stripe_row, answer, at
    ):
        refusal = self.NOT_MEASURED[answer]
        ending = {**self.LIVE, "cancel_at_period_end": True}
        wire.answers = [refusal] if at == "read" else [(200, self.LIVE), refusal]
        with pytest.raises(_pending()):
            _close(user)
        wire.answers = [(200, self.LIVE), (200, ending)]
        _close(user)
        wire.answers = [refusal] if at == "read" else [(200, ending), refusal]
        with pytest.raises(_pending()):
            _reopen(user)
        stripe_row.refresh_from_db()
        assert stripe_row.cancel_at_period_end is True

    @pytest.mark.django_db
    def test_a_key_of_another_account_holds_every_step(self, wire, user, stripe_row):
        """It knows neither the subscription nor the customer."""
        for step in (_close, _request_erasure):
            wire.answers = [self.GONE, self.GONE]
            with pytest.raises(_pending()):
                step(user)
        ending = {**self.LIVE, "cancel_at_period_end": True}
        wire.answers = [(200, self.LIVE), (200, ending), self.GONE, self.GONE]
        _close(user)
        with pytest.raises(_pending()):
            _reopen(user)
        stripe_row.refresh_from_db()
        assert stripe_row.stripe_subscription_id == SUB

    @pytest.mark.django_db
    def test_a_missing_subscription_completes_every_step(self, wire, user, stripe_row):
        wire.answers = [(200, self.LIVE), (200, self.LIVE), self.GONE, self.CUSTOMER,
                        self.GONE, self.DELETED_CUSTOMER]
        _close(user)
        _reopen(user)
        assert len(_request_erasure(user)) == 1
        assert [r[1].rsplit("/v1/")[1] for r in wire.requests[2:]] == [
            f"subscriptions/{SUB}", f"customers/{CUS}"] * 2

    @pytest.mark.django_db
    @pytest.mark.parametrize("answer", NOT_MEASURED)
    def test_an_unreadable_customer_is_no_answer(self, wire, user, stripe_row, answer):
        from stapel_billing.account_closure import release_held_erasure

        wire.answers = [self.GONE, self.NOT_MEASURED[answer]]
        with pytest.raises(_pending()):
            _request_erasure(user)
        wire.answers = [self.GONE, self.NOT_MEASURED[answer]]
        with pytest.raises(Exception):
            release_held_erasure(stripe_row.pk, actor="7", reason="checked")
        assert not ErasureRelease.objects.exists()

    @pytest.mark.parametrize("answer", NOT_MEASURED)
    def test_a_refused_read_is_not_a_missing_subscription(self, wire, adapter, answer):
        import stripe

        wire.answers = [self.NOT_MEASURED[answer]]
        with pytest.raises(stripe.StripeError):
            adapter.fetch_subscription(SUB)

    @pytest.mark.django_db
    def test_the_customer_read_and_the_expiry_are_bounded(
        self, wire, user, stripe_row, monkeypatch
    ):
        from stapel_billing.providers.stripe import StripeProvider

        paths, real = [], StripeProvider._bounded_call

        def spy(self, stripe, path, *args):
            paths.append(path)
            return real(self, stripe, path, *args)

        monkeypatch.setattr(StripeProvider, "_bounded_call", spy)
        _open_session(user)
        wire.answers = [self.GONE, self.CUSTOMER, (200, {"id": "cs_open"})]
        _request_erasure(user)
        assert paths == ["subscriptions.retrieve", "customers.retrieve",
                         "checkout.sessions.expire"]

    def test_the_state_of_a_session_is_only_read(self, wire, adapter):
        import stripe

        from stapel_billing.providers.base import ProviderUnavailable

        for status in ("open", "complete", "expired"):
            wire.answers = [(200, {"id": "cs_1", "status": status})]
            assert adapter.checkout_session_state("cs_1") == status
        wire.answers = [self.GONE, (200, {"id": "cs_1", "status": "new"}), (403, {})]
        assert adapter.checkout_session_state("cs_1") == "missing"
        with pytest.raises(ProviderUnavailable):
            adapter.checkout_session_state("cs_1")
        with pytest.raises(stripe.StripeError):
            adapter.checkout_session_state("cs_1")
        assert {method for method, *_ in wire.requests} == {"get"}

    def test_the_customer_answers(self, wire, adapter):
        import stripe

        from stapel_billing.providers.base import ProviderUnavailable

        wire.answers = [self.CUSTOMER, self.DELETED_CUSTOMER, self.GONE,
                        (200, {"id": "cus_else", "object": "customer"}), (500, {})]
        assert adapter.customer_exists(CUS) is True
        assert adapter.customer_exists(CUS) is True
        assert adapter.customer_exists(CUS) is False
        with pytest.raises(ProviderUnavailable):
            adapter.customer_exists(CUS)
        with pytest.raises(stripe.StripeError):
            adapter.customer_exists(CUS)

    @pytest.mark.django_db
    def test_an_open_session_is_expired_over_the_wire(self, wire, user, stripe_row):
        _open_session(user)
        wire.answers = [(200, {**self.LIVE, "status": "canceled"}),
                        (200, {"id": "cs_open", "object": "checkout.session",
                               "status": "expired"})]
        assert len(_request_erasure(user)) == 1
        assert wire.requests[-1][0] == "post"
        assert wire.requests[-1][1].endswith("/v1/checkout/sessions/cs_open/expire")
        assert "sub_closing" not in wire.requests[-1][1]

    @pytest.fixture
    def slow_server(self, monkeypatch, adapter):
        """A provider that accepts the request and feeds its answer slowly."""
        import socket
        import threading

        import stripe

        listener = socket.create_server(("127.0.0.1", 0))
        accepted, stop = [], threading.Event()

        def serve():
            while True:
                try:
                    connection, _ = listener.accept()
                except OSError:
                    return
                accepted.append(connection)
                try:
                    connection.recv(4096)
                    connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 1000\r\n\r\n")
                    while not stop.wait(0.05):
                        connection.sendall(b" ")
                except OSError:
                    pass

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        monkeypatch.setattr(stripe, "default_http_client", None)
        monkeypatch.setattr(
            stripe, "api_base", f"http://127.0.0.1:{listener.getsockname()[1]}")
        yield accepted
        stop.set()
        listener.close()
        for connection in accepted:
            connection.close()

    @pytest.mark.parametrize("operation", [
        "fetch_subscription", "cancel_subscription", "cancel_subscription_now",
        "resume_subscription", "customer_exists", "expire_checkout_session",
        "checkout_session_state"])
    def test_a_bounded_call_ends_at_its_deadline_after_one_attempt(
        self, slow_server, adapter, monkeypatch, operation
    ):
        import time

        import stripe

        from stapel_billing.providers.base import ProviderUnavailable

        monkeypatch.setattr(type(adapter), "SUBSCRIPTION_CALL_DEADLINE_SECONDS", 0.5)
        started = time.monotonic()
        with adapter.bounded_calls(), pytest.raises((stripe.StripeError, ProviderUnavailable)):
            getattr(adapter, operation)(SUB)
        assert time.monotonic() - started < 3
        assert len(slow_server) == 1

    def test_a_bounded_call_tells_the_sdk_not_to_retry(
        self, wire, adapter, configure, monkeypatch
    ):
        configure(STRIPE_LOOKUP_USES_SDK_HTTP_CLIENT=True)
        retries, send = [], wire.request_with_retries

        def spy(*args, **kwargs):
            retries.append(kwargs.get("max_network_retries"))
            return send(*args, **kwargs)

        monkeypatch.setattr(wire, "request_with_retries", spy)
        wire.answers = [(200, self.LIVE)]
        with adapter.bounded_calls():
            adapter.fetch_subscription(SUB)
        assert retries == [0]

    @pytest.mark.django_db
    def test_every_closure_call_is_bounded(self, wire, user, stripe_row, monkeypatch):
        from stapel_billing.providers.stripe import StripeProvider, _bounded

        seen, real = [], StripeProvider._subscription_call

        def spy(self, stripe, operation, *args):
            seen.append((operation, _bounded.get()))
            return real(self, stripe, operation, *args)

        monkeypatch.setattr(StripeProvider, "_subscription_call", spy)
        ending = {**self.LIVE, "cancel_at_period_end": True}
        wire.answers = [(200, self.LIVE), (200, ending), (200, ending), (200, self.LIVE),
                        (200, self.LIVE), (200, {**self.LIVE, "status": "canceled"})]
        _close(user)
        _reopen(user)
        _request_erasure(user)
        assert seen == [("retrieve", True), ("update", True), ("retrieve", True),
                        ("update", True), ("retrieve", True), ("cancel", True)]
        assert _bounded.get() is False

    def test_an_answer_that_is_not_canceled_raises(self, wire, adapter):
        from stapel_billing.providers.base import ProviderUnavailable

        wire.answers = [(200, {"id": SUB, "object": "subscription", "status": "active"})]
        with pytest.raises(ProviderUnavailable):
            adapter.cancel_subscription_now(SUB)

    def test_resume_unsets_the_flag(self, wire, adapter):
        wire.answers = [(200, {"id": SUB, "object": "subscription", "status": "active"})]
        adapter.resume_subscription(SUB)
        method, url, body, _ = wire.requests[0]
        assert method == "post" and url.endswith(f"/v1/subscriptions/{SUB}")
        assert "cancel_at_period_end=false" in str(body).lower()

    @pytest.mark.django_db
    def test_an_erasure_whose_cancel_timed_out_completes_on_the_retry(
        self, wire, adapter, user, configure
    ):
        import stripe

        from stapel_billing.providers.stripe import StripeProvider

        configure(PAYMENT_PROVIDER=_path(StripeProvider),
                  STRIPE_LOOKUP_USES_SDK_HTTP_CLIENT=True)
        row = Subscription.objects.create(
            user=user, plan="pro", stripe_subscription_id=SUB, stripe_customer_id=CUS)
        live = {"id": SUB, "object": "subscription", "status": "active",
                "cancel_at_period_end": False}
        wire.answers = [
            (200, live), stripe.APIConnectionError("read timed out"),
            (200, {**live, "status": "canceled"}),
        ]
        with pytest.raises(_pending()):
            _request_erasure(user)
        assert _request_erasure.receipts == []
        row.refresh_from_db()
        assert row.stripe_subscription_id == SUB

        assert len(_request_erasure(user)) == 1
        assert [r[0] for r in wire.requests] == ["get", "delete", "get"]

    @pytest.mark.parametrize("call", ["cancel_subscription_now", "resume_subscription"])
    def test_an_unconfigured_provider_refuses(self, stripe_disabled, call):
        from stapel_billing.providers.base import ProviderNotConfiguredError
        from stapel_billing.providers.stripe import StripeProvider

        with pytest.raises(ProviderNotConfiguredError):
            getattr(StripeProvider(), call)(SUB)
