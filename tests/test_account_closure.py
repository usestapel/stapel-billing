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
from django.db import transaction

from stapel_core.comm.registry import action_registry
from stapel_core.gdpr import register_gdpr_owner

from stapel_billing.conf import billing_settings
from stapel_billing.gdpr import OWNER, SUBJECT_TYPES, BillingGDPRProvider, erase_subject
from stapel_billing.models import (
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


class NoFetchProvider(ClosingProvider):
    def fetch_subscription(self, subscription_id):
        return PaymentProvider.fetch_subscription(self, subscription_id)


class PeriodEndOnlyProvider(ClosingProvider):
    """An adapter written before the two optional calls existed."""

    cancel_subscription_now = PaymentProvider.__dict__.get("cancel_subscription_now")
    resume_subscription = PaymentProvider.__dict__.get("resume_subscription")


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

        real = account_closure.stop_subscriptions_for_erasure

        def then_checkout(key):
            settled = real(key)
            Subscription.objects.update(**{field: "newer"})
            return settled

        with patch.object(
            account_closure, "stop_subscriptions_for_erasure", then_checkout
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
        assert ProviderGrant.objects.count() == 0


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
        assert STATE.ops("cancel_at_period_end") == [SUB]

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

    def test_an_adapter_without_resume_is_reported(
        self, user, subscription, configure, caplog
    ):
        configure(PAYMENT_PROVIDER=_path(PeriodEndOnlyProvider))
        _close(user)
        _reopen(user)
        assert "cannot resume" in caplog.text
        subscription.refresh_from_db()
        assert subscription.cancel_at_period_end is True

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

    def test_a_cancellation_handled_during_the_cancel_wins(self, user, subscription):
        def reopened():
            STATE.on_cancel = None
            with transaction.atomic():
                ProviderGrant.objects.filter(
                    scope=ProviderGrant.SCOPE_CLOSURE_RENEWAL_OFF).delete()
                _reopen(user)

        STATE.on_cancel = reopened
        _close(user)
        assert STATE.subscriptions[SUB]["cancel_at_period_end"] is False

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

        configure(PAYMENT_PROVIDER=_path(StripeProvider))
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
