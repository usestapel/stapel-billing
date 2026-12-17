"""A second subscription of one user: routing, the provider clock, the safeguard.

MODULE.md, "Duplicate subscriptions". A user's row names one provider
subscription. A second one can still be paid for; these tests pin what
happens then: events of the second one never touch the row that names the
first, a customer who cancelled and bought again ends ``active`` at once,
and when two renewing subscriptions exist the paid session is granted, one
stays, the other is cancelled after commit (retried until confirmed), a
review row and one fact record it, and the customer is told.

No real provider is called: ``SubscriptionsProvider`` answers from a dict.
"""
import json
import sys
from datetime import datetime, timezone as dt_timezone

import pytest
from django.db import connection, transaction
from django.test.utils import CaptureQueriesContext

from stapel_billing import services
from stapel_billing.catalog import PlanCatalogEntry, get_plan
from stapel_billing.conf import billing_settings
from stapel_billing.models import (
    CreditDebt,
    CreditLot,
    LotSource,
    PendingSubscriptionPeriod,
    ProviderGrant,
    StripeWebhookEvent,
    Subscription,
    SubscriptionStatus,
    Transaction,
    TransactionType,
    Wallet,
)
from stapel_billing.providers.base import PaymentProvider
from stapel_core.comm import action_registry

from .plans import host_style_plans
from .stripe_ids import sid
from .test_webhooks import WEBHOOK_URL

#: 2026-09-15T12:00:00Z, whole seconds as the provider stamps them.
T = 1789473600
DAY = 86400
#: Period ends far enough out to be real future deadlines, and different.
A_END = 4070908800  # 2099-01-01
B_END = 4102444800  # 2100-01-01

#: The review rows as stored (``ProviderGrant``): literal values, so this
#: module also collects against a release that has no such constants.
LOCAL = "local"
DUP = "duplicate_subscription"
DUP_CANCELLED = "duplicate_subscription_cancelled"
DUP_RESOLVED = "duplicate_subscription_resolved"

A, B = sid("sub", "dup-a"), sid("sub", "dup-b")
CUS_A, CUS_B = sid("cus", "dup-a"), sid("cus", "dup-b")


def at(epoch):
    return datetime.fromtimestamp(epoch, tz=dt_timezone.utc)


def settle_plan_checkouts():
    """The hourly task, imported late so this module collects on any release."""
    from stapel_billing.tasks import settle_plan_checkouts as task

    return task()


# ─── The provider ───────────────────────────────────────────


class _State:
    def __init__(self):
        self.reset()

    def reset(self):
        self.subscriptions = {}
        self.unavailable = set()
        self.cancel_failures = 0
        self.calls = []

    def ops(self, op):
        return [ref for name, ref in self.calls if name == op]


STATE = _State()


class SubscriptionsProvider(PaymentProvider):
    """Verifies by decoding JSON; answers subscriptions from ``STATE``."""

    name = "subscriptions-test"

    def create_checkout_session(self, *, user, package, plan, success_url, cancel_url):
        return ("https://subscriptions.test/checkout", sid("cs", "subscriptions"))

    def create_portal_session(self, *, customer_id, return_url):
        return "https://subscriptions.test/portal"

    def verify_webhook(self, payload, signature):
        return json.loads(payload)

    def fetch_subscription(self, subscription_id):
        STATE.calls.append(("fetch", subscription_id))
        if subscription_id in STATE.unavailable:
            raise ConnectionError("provider timed out")
        obj = STATE.subscriptions.get(subscription_id)
        return json.loads(json.dumps(obj)) if obj is not None else None

    def cancel_subscription(self, subscription_id):
        STATE.calls.append(("cancel", subscription_id))
        if STATE.cancel_failures:
            STATE.cancel_failures -= 1
            raise ConnectionError("cancel timed out")
        STATE.subscriptions[subscription_id]["cancel_at_period_end"] = True


PROVIDER_PATH = f"{SubscriptionsProvider.__module__}.{SubscriptionsProvider.__qualname__}"


class NoFetchProvider(SubscriptionsProvider):
    """Cannot re-read a subscription: the base class's ``NotImplementedError``."""

    name = "no-fetch-test"

    def fetch_subscription(self, subscription_id):
        STATE.calls.append(("fetch", subscription_id))
        return PaymentProvider.fetch_subscription(self, subscription_id)


NO_FETCH_PATH = f"{NoFetchProvider.__module__}.{NoFetchProvider.__qualname__}"

#: A plan priced in another currency than the shipped ladder (USD).
EUR_PLAN = PlanCatalogEntry(
    slug="pro_eur",
    name="Pro (EUR)",
    price_cents=1000,
    monthly_credits_included=300,
    storage_limit_bytes=0,
    description="The pro plan, sold in euros.",
    currency="EUR",
)


@pytest.fixture(autouse=True)
def provider(settings):
    STATE.reset()
    settings.STAPEL_BILLING = {
        **getattr(settings, "STAPEL_BILLING", {}),
        "PAYMENT_PROVIDER": PROVIDER_PATH,
        "PLANS": [*host_style_plans(), EUR_PLAN],
    }
    billing_settings.reload()
    yield STATE
    billing_settings.reload()


@pytest.fixture
def facts():
    buckets = {}
    for name in ("subscription.duplicate_detected", "payment.completed", "subscription.changed"):
        bucket = []
        buckets[name] = bucket
        action_registry.subscribe(name, bucket.append)
    yield buckets
    for name, bucket in buckets.items():
        handlers = action_registry._subscribers.get(name, [])
        if bucket.append in handlers:
            handlers.remove(bucket.append)


class _Notifier:
    def __init__(self):
        self.calls = []

    def __call__(self, notification_type, **kwargs):
        self.calls.append((notification_type, kwargs))
        return True

    def of(self, notification_type):
        return [kw for name, kw in self.calls if name == notification_type]


@pytest.fixture
def notifier(monkeypatch):
    recorder = _Notifier()
    monkeypatch.setattr("stapel_core.notifications.request_notification", recorder)
    return recorder


@pytest.fixture
def fake_stripe(monkeypatch, settings):
    from .test_stripe_provider import _FakeStripe

    fake = _FakeStripe()
    monkeypatch.setitem(sys.modules, "stripe", fake)
    settings.STRIPE_SECRET_KEY = "sk_test_fake"
    settings.STRIPE_WEBHOOK_SECRET = "whsec_fake"
    return fake


# ─── Builders ───────────────────────────────────────────────


def provider_subscription(
    sub_id, *, customer, status="active", created=T - 90 * DAY, start=None,
    end=A_END, cancel_at_period_end=False,
):
    STATE.subscriptions[sub_id] = {
        "id": sub_id,
        "object": "subscription",
        "customer": customer,
        "status": status,
        "created": created,
        "cancel_at_period_end": cancel_at_period_end,
        "current_period_start": start if start is not None else created,
        "current_period_end": end,
    }
    return STATE.subscriptions[sub_id]


def local_row(user, *, sub_id=A, customer=CUS_A, plan="pro", status="active",
              clock=None, end=A_END):
    return Subscription.objects.create(
        user=user,
        plan=plan,
        status=status,
        stripe_subscription_id=sub_id,
        stripe_customer_id=customer,
        last_provider_event_at=at(clock) if clock else None,
        current_period_end=at(end) if end else None,
    )


def checkout(user, *, seed, plan, sub_id=B, customer=CUS_B, created=T, invoice=None):
    entry = get_plan(plan)
    return {
        "id": sid("evt", f"checkout:{seed}"),
        "type": "checkout.session.completed",
        "created": created,
        "data": {
            "object": {
                "id": sid("cs", seed),
                "mode": "subscription",
                "payment_status": "paid",
                "currency": entry.currency.lower(),
                "amount_total": entry.price_cents,
                "customer": customer,
                "subscription": sub_id,
                "invoice": invoice,
                "client_reference_id": str(user.id),
                "metadata": {"user_id": str(user.id), "plan": plan},
            }
        },
    }


def subscription_event(seed, type_, *, sub_id, customer, status, created, user=None,
                       end=None):
    obj = {"id": sub_id, "customer": customer, "status": status}
    if end is not None:
        obj["current_period_end"] = end
    if user is not None:
        obj["metadata"] = {"user_id": str(user.id), "plan": "pro"}
    return {"id": sid("evt", seed), "type": type_, "created": created,
            "data": {"object": obj}}


def renewal(seed, *, sub_id, amount=1500, user=None, event_seed=None):
    details = {"subscription": sub_id, "metadata": {}}
    if user is not None:
        details["metadata"] = {"user_id": str(user.id)}
    return {
        "id": sid("evt", f"renewal:{event_seed or seed}"),
        "type": "invoice.paid",
        "created": T + 31 * DAY,
        "data": {"object": {
            "id": sid("in", seed),
            "object": "invoice",
            "billing_reason": "subscription_cycle",
            "status": "paid",
            "amount_paid": amount,
            "currency": "usd",
            "parent": {"type": "subscription_details", "subscription_details": details},
        }},
    }


def post(client, event, status=200):
    resp = client.post(
        WEBHOOK_URL,
        data=json.dumps(event),
        content_type="application/json",
        HTTP_STRIPE_SIGNATURE="good",
    )
    assert resp.status_code == status, resp.content
    return resp


def row_state(sub):
    return Subscription.objects.filter(pk=sub.pk).values().get()


def reviews(scope=DUP):
    return sorted(
        ProviderGrant.objects.filter(provider=LOCAL, scope=scope).values_list(
            "external_id", flat=True
        )
    )


def two_renewing(user, *, row_plan="pro", a_created=T - 90 * DAY, b_created=T):
    provider_subscription(A, customer=CUS_A, created=a_created, end=A_END)
    provider_subscription(B, customer=CUS_B, created=b_created, start=T, end=B_END)
    return local_row(user, plan=row_plan)


# ─── Routing: a second subscription never touches the first one's row ───


@pytest.mark.django_db
class TestRoutingNeverCrossesSubscriptions:
    @pytest.mark.parametrize("by", ["user_id", "customer"])
    def test_updated_and_deleted_of_another_subscription_leave_the_row_unchanged(
        self, api_client, user, by
    ):
        sub = local_row(user, clock=T - DAY)
        before = row_state(sub)
        customer = CUS_A if by == "customer" else CUS_B
        owner = user if by == "user_id" else None

        post(api_client, subscription_event(
            f"route-upd-{by}", "customer.subscription.updated", sub_id=B,
            customer=customer, status="past_due", created=T, user=owner, end=B_END,
        ))
        assert row_state(sub) == before
        post(api_client, subscription_event(
            f"route-del-{by}", "customer.subscription.deleted", sub_id=B,
            customer=customer, status="canceled", created=T + 1, user=owner,
        ))
        assert row_state(sub) == before

    def test_a_row_naming_no_subscription_still_adopts_by_user_id(self, api_client, user):
        sub = Subscription.objects.create(user=user, plan="pro")
        post(api_client, subscription_event(
            "route-adopt", "customer.subscription.updated", sub_id=B,
            customer=CUS_B, status="active", created=T, user=user, end=B_END,
        ))
        sub.refresh_from_db()
        assert (sub.stripe_subscription_id, sub.stripe_customer_id) == (B, CUS_B)
        assert sub.current_period_end == at(B_END)

    def test_events_of_a_recorded_duplicate_are_dropped_not_parked(self, api_client, user):
        sub = local_row(user)
        ProviderGrant.objects.create(provider=LOCAL, scope=DUP, external_id=B)
        before = row_state(sub)

        event = subscription_event(
            "route-loser", "customer.subscription.updated", sub_id=B,
            customer=CUS_B, status="active", created=T, user=user, end=B_END,
        )
        post(api_client, event)

        assert row_state(sub) == before
        assert not PendingSubscriptionPeriod.objects.filter(stripe_subscription_id=B).exists()
        log = StripeWebhookEvent.objects.get(stripe_event_id=event["id"])
        assert log.processed_at is not None and log.error == ""

    def test_the_plan_checkout_puts_the_buyer_on_the_subscription(self, fake_stripe, user):
        from stapel_billing.providers.stripe import StripeProvider

        StripeProvider().create_checkout_session(
            user=user, package=None, plan="pro",
            success_url="https://shop.example/ok", cancel_url="https://shop.example/no",
        )
        sent = fake_stripe.calls["checkout"]
        assert sent["subscription_data"] == {
            "metadata": {"user_id": str(user.id), "plan": "pro"}
        }
        assert sent["metadata"] == {"user_id": str(user.id), "plan": "pro"}


# ─── The provider clock belongs to a subscription ───────────


@pytest.mark.django_db
class TestCancelledThenBoughtAgain:
    def test_the_new_subscription_is_active_at_once_with_its_own_period(
        self, api_client, user, facts, notifier
    ):
        provider_subscription(A, customer=CUS_A, status="canceled", end=T - 10 * DAY)
        provider_subscription(B, customer=CUS_B, created=T, start=T, end=B_END)
        local_row(user, status=SubscriptionStatus.CANCELLED, clock=T - 5 * DAY,
                  end=T - 10 * DAY)

        post(api_client, checkout(user, seed="again", plan="pro"))
        # B's own update, stamped a second BEFORE the checkout, delivered after.
        post(api_client, subscription_event(
            "again-upd", "customer.subscription.updated", sub_id=B, customer=CUS_B,
            status="active", created=T - 1, user=user, end=B_END,
        ))

        sub = Subscription.objects.get(user=user)
        assert (sub.stripe_subscription_id, sub.status) == (B, SubscriptionStatus.ACTIVE)
        assert sub.current_period_end == at(B_END)
        assert sub.last_provider_event_at == at(T)
        assert sub.cancelled_at is None and sub.cancel_at_period_end is False
        assert sub.is_active
        assert CreditLot.objects.get(wallet__user=user).expires_at == at(B_END)
        assert reviews() == []
        assert facts["subscription.duplicate_detected"] == []
        assert notifier.of("billing.duplicate_subscription") == []

    def test_prepare_writes_no_clock_and_does_not_touch_the_row(self, user):
        provider_subscription(A, customer=CUS_A, status="canceled", end=T - 10 * DAY)
        provider_subscription(B, customer=CUS_B, created=T, start=T, end=B_END)
        sub = local_row(user, status=SubscriptionStatus.CANCELLED, clock=T - 5 * DAY)
        before = row_state(sub)
        event = checkout(user, seed="prep", plan="pro", created=T)

        services._prepare_checkout_completed(json.loads(json.dumps(event)))

        assert row_state(sub) == before
        parked = PendingSubscriptionPeriod.objects.get(stripe_subscription_id=B)
        assert parked.provider_event_at == at(T)
        assert parked.current_period_end == at(B_END)
        assert sorted(STATE.ops("fetch")) == sorted([A, B])

    def test_a_first_purchase_asks_the_provider_nothing(self, api_client, user):
        post(api_client, checkout(user, seed="first", plan="pro"))
        assert STATE.calls == []
        assert Subscription.objects.get(user=user).stripe_subscription_id == B

    def test_a_missing_old_subscription_is_adopted_over(self, api_client, user):
        provider_subscription(B, customer=CUS_B, created=T, start=T, end=B_END)
        local_row(user)

        post(api_client, checkout(user, seed="missing", plan="pro"))

        sub = Subscription.objects.get(user=user)
        assert (sub.stripe_subscription_id, sub.status) == (B, SubscriptionStatus.ACTIVE)
        assert reviews() == [] and STATE.ops("cancel") == []

    @pytest.mark.parametrize("old", ["canceled", "incomplete_expired", "cancel_pending"])
    def test_an_old_subscription_that_will_not_renew_is_adopted_over(
        self, api_client, user, facts, notifier, old
    ):
        provider_subscription(
            A, customer=CUS_A,
            status="active" if old == "cancel_pending" else old,
            cancel_at_period_end=old == "cancel_pending",
        )
        provider_subscription(B, customer=CUS_B, created=T, start=T, end=B_END)
        local_row(user, plan="team")

        post(api_client, checkout(user, seed=f"adopt-{old}", plan="pro"))

        sub = Subscription.objects.get(user=user)
        assert (sub.stripe_subscription_id, sub.plan) == (B, "pro")
        assert reviews() == [] and STATE.ops("cancel") == []
        assert facts["subscription.duplicate_detected"] == []
        assert notifier.of("billing.duplicate_subscription") == []


# ─── Measurement first: nothing is decided unmeasured ───────


@pytest.mark.django_db
class TestUnmeasuredDecidesNothing:
    @pytest.mark.parametrize("unreachable", ["old", "new"])
    def test_an_unavailable_measurement_leaves_the_event_for_redelivery(
        self, api_client, user, unreachable
    ):
        sub = two_renewing(user)
        before = row_state(sub)
        STATE.unavailable = {A if unreachable == "old" else B}
        event = checkout(user, seed=f"unavail-{unreachable}", plan="team")

        post(api_client, event, status=500)

        log = StripeWebhookEvent.objects.get(stripe_event_id=event["id"])
        assert log.processed_at is None
        assert "could not be measured" in log.error
        assert row_state(sub) == before
        assert not Wallet.objects.filter(user=user).exists()
        assert reviews() == [] and STATE.ops("cancel") == []

        STATE.unavailable = set()
        post(api_client, event)
        assert reviews() == [A]

    def test_a_session_subscription_the_provider_does_not_know_is_retried(
        self, api_client, user
    ):
        provider_subscription(A, customer=CUS_A)
        sub = local_row(user)
        before = row_state(sub)
        event = checkout(user, seed="unknown-b", plan="team")

        post(api_client, event, status=500)

        assert StripeWebhookEvent.objects.get(stripe_event_id=event["id"]).processed_at is None
        assert row_state(sub) == before
        assert not Wallet.objects.filter(user=user).exists()

    def test_the_handler_without_its_prepare_step_refuses(self, user):
        sub = two_renewing(user)
        before = row_state(sub)

        with pytest.raises(services.SubscriptionNotMeasured):
            services.handle_checkout_completed(checkout(user, seed="noprep", plan="team"))

        assert row_state(sub) == before
        assert not Transaction.objects.exists() and reviews() == []

    def test_the_provider_is_never_asked_inside_a_transaction(self):
        provider_subscription(A, customer=CUS_A)
        with transaction.atomic():
            measured = services.measure_subscription(A)
        assert measured.outcome == services.UNAVAILABLE
        assert STATE.calls == []


@pytest.mark.django_db
class TestMeasureSubscription:
    def test_measured(self):
        provider_subscription(A, customer=CUS_A, cancel_at_period_end=True)
        measured = services.measure_subscription(A)
        assert measured.outcome == services.MEASURED
        assert measured.is_live and not measured.is_renewing
        assert measured.subscription["id"] == A

    def test_missing(self):
        measured = services.measure_subscription(A)
        assert measured.outcome == services.MISSING and not measured.is_live

    def test_a_raising_provider_is_unavailable_not_an_exception(self):
        STATE.unavailable = {A}
        measured = services.measure_subscription(A)
        assert measured.outcome == services.UNAVAILABLE
        assert "ConnectionError" in measured.error

    def test_a_provider_that_cannot_read_subscriptions_is_unsupported(self, settings):
        from .test_webhooks import PROVIDER_PATH as JSON_PROVIDER

        settings.STAPEL_BILLING = {**settings.STAPEL_BILLING, "PAYMENT_PROVIDER": JSON_PROVIDER}
        billing_settings.reload()
        measured = services.measure_subscription(A)
        assert measured.outcome == "unsupported"
        assert "NotImplementedError" in measured.error
        assert not measured.is_live and not measured.is_renewing

    def test_it_writes_nothing(self):
        provider_subscription(A, customer=CUS_A)
        with CaptureQueriesContext(connection) as queries:
            services.measure_subscription(A)
        assert [q["sql"] for q in queries.captured_queries] == []


# ─── Two renewing subscriptions ─────────────────────────────


@pytest.mark.django_db
class TestTwoRenewingSubscriptions:
    def test_the_dearer_new_one_stays_and_the_old_one_is_cancelled(
        self, api_client, user, facts, notifier, django_capture_on_commit_callbacks
    ):
        two_renewing(user, row_plan="pro")
        event = checkout(user, seed="dearer", plan="team")

        with django_capture_on_commit_callbacks(execute=True):
            post(api_client, event)

        sub = Subscription.objects.get(user=user)
        assert (sub.stripe_subscription_id, sub.stripe_customer_id, sub.plan) == (B, CUS_B, "team")
        assert sub.status == SubscriptionStatus.ACTIVE and sub.is_active
        assert sub.current_period_end == at(B_END)
        txn = Transaction.objects.get(wallet__user=user)
        assert (txn.credits_delta, txn.amount_cents) == (600, 2500)
        assert txn.metadata["stripe_subscription_id"] == B
        assert txn.metadata["duplicate_of"] == A
        assert CreditLot.objects.get(wallet__user=user).expires_at == at(B_END)
        assert reviews() == [A]
        assert STATE.ops("cancel") == [A]
        assert reviews(DUP_CANCELLED) == [A]

        (fact,) = [e.payload for e in facts["subscription.duplicate_detected"]]
        assert {k: fact[k] for k in (
            "user_id", "loser_subscription_id", "kept_subscription_id", "kept_plan",
            "loser_plan", "rule", "session_id",
        )} == {
            "user_id": str(user.id), "loser_subscription_id": A,
            "kept_subscription_id": B, "kept_plan": "team", "loser_plan": "pro",
            "rule": "higher_price", "session_id": event["data"]["object"]["id"],
        }
        assert len(facts["payment.completed"]) == 1
        (letter,) = notifier.of("billing.duplicate_subscription")
        assert letter["user_id"] == str(user.id)
        assert letter["variables"]["kept_item_name"] == "Team"
        assert letter["variables"]["loser_item_name"] == "Pro"

    def test_the_dearer_old_one_stays_and_the_new_one_is_cancelled(
        self, api_client, user, facts, notifier, django_capture_on_commit_callbacks
    ):
        sub = two_renewing(user, row_plan="team")
        before = row_state(sub)

        with django_capture_on_commit_callbacks(execute=True):
            post(api_client, checkout(user, seed="cheaper", plan="pro"))

        assert row_state(sub) == before
        txn = Transaction.objects.get(wallet__user=user)
        assert (txn.credits_delta, txn.amount_cents) == (300, 1500)
        assert txn.metadata["stripe_subscription_id"] == B
        assert txn.metadata["duplicate_of"] == A
        # Dated from the session's own measured period: no event of B will.
        assert CreditLot.objects.get(wallet__user=user).expires_at == at(B_END)
        assert not PendingSubscriptionPeriod.objects.filter(stripe_subscription_id=B).exists()
        assert reviews() == [B] and STATE.ops("cancel") == [B]
        (fact,) = [e.payload for e in facts["subscription.duplicate_detected"]]
        assert (fact["kept_subscription_id"], fact["loser_subscription_id"]) == (A, B)
        assert facts["subscription.changed"] == []
        (letter,) = notifier.of("billing.duplicate_subscription")
        assert letter["variables"]["kept_item_name"] == "Team"

    def test_a_redelivery_changes_nothing(
        self, api_client, user, facts, notifier, django_capture_on_commit_callbacks
    ):
        two_renewing(user, row_plan="pro")
        event = checkout(user, seed="again-dup", plan="team")
        with django_capture_on_commit_callbacks(execute=True):
            post(api_client, event)
        sub = Subscription.objects.get(user=user)
        before = row_state(sub)
        calls = list(STATE.calls)

        assert post(api_client, event).json()["status"] == "duplicate"
        second = json.loads(json.dumps(event))
        second["id"] = sid("evt", "checkout:again-dup:second")
        with django_capture_on_commit_callbacks(execute=True):
            post(api_client, second)

        assert row_state(sub) == before
        assert Transaction.objects.filter(wallet__user=user).count() == 1
        assert Wallet.objects.get(user=user).balance == 600
        assert reviews() == [A]
        assert len(facts["subscription.duplicate_detected"]) == 1
        assert len(notifier.of("billing.duplicate_subscription")) == 1
        assert STATE.calls == calls

    @pytest.mark.parametrize(
        "row_plan, session_plan, a_created, b_created, kept, rule",
        [
            ("pro", "team", T - 90 * DAY, T, B, "higher_price"),
            ("team", "pro", T - 90 * DAY, T, A, "higher_price"),
            ("pro", "pro", T - 90 * DAY, T, B, "equal_price_newer"),
            ("pro", "pro", T + 60, T, A, "equal_price_newer"),
            ("pro", "pro_eur", T - 90 * DAY, T, B, "other_currency_newer"),
            ("pro", "pro_eur", T + 60, T, A, "other_currency_newer"),
            ("legacy", "starter", T - 90 * DAY, T, B, "unknown_plan_loses"),
        ],
    )
    def test_which_subscription_stays(
        self, api_client, user, facts, row_plan, session_plan, a_created, b_created,
        kept, rule,
    ):
        two_renewing(user, row_plan=row_plan, a_created=a_created, b_created=b_created)

        post(api_client, checkout(user, seed=f"rule-{row_plan}-{session_plan}-{a_created}",
                                  plan=session_plan))

        assert Subscription.objects.get(user=user).stripe_subscription_id == kept
        (fact,) = [e.payload for e in facts["subscription.duplicate_detected"]]
        assert fact["rule"] == rule
        assert fact["kept_subscription_id"] == kept
        assert fact["loser_subscription_id"] == ({A, B} - {kept}).pop()

    def test_a_kept_rows_own_update_after_the_decision_is_applied(self, api_client, user):
        """The row keeps A; A's own update, created after the checkout, applies."""
        two_renewing(user, row_plan="team")
        post(api_client, checkout(user, seed="kept-clock", plan="pro"))
        assert Subscription.objects.get(user=user).stripe_subscription_id == A

        post(api_client, {
            "id": sid("evt", "kept-clock-upd"),
            "type": "customer.subscription.updated",
            "created": T + 1,
            "data": {"object": {
                "id": A, "customer": CUS_A, "status": "active",
                "cancel_at_period_end": True, "current_period_end": A_END,
            }},
        })

        sub = Subscription.objects.get(user=user)
        assert sub.cancel_at_period_end is True
        assert sub.last_provider_event_at == at(T + 1)

    def test_a_paid_session_beats_a_dearer_past_due_row(
        self, api_client, user, facts, django_capture_on_commit_callbacks
    ):
        provider_subscription(A, customer=CUS_A, status="past_due", end=A_END)
        provider_subscription(B, customer=CUS_B, created=T, start=T, end=B_END)
        local_row(user, plan="team", status=SubscriptionStatus.PAST_DUE)

        with django_capture_on_commit_callbacks(execute=True):
            post(api_client, checkout(user, seed="pastdue", plan="pro"))

        sub = Subscription.objects.get(user=user)
        assert (sub.stripe_subscription_id, sub.plan, sub.status) == (
            B, "pro", SubscriptionStatus.ACTIVE,
        )
        assert STATE.ops("cancel") == [A]
        (fact,) = [e.payload for e in facts["subscription.duplicate_detected"]]
        assert (fact["rule"], fact["kept_subscription_id"]) == ("paid_over_unpaid", B)

    def test_a_session_subscription_that_will_not_renew_does_not_displace_the_row(
        self, api_client, user, facts
    ):
        sub = two_renewing(user, row_plan="pro")
        STATE.subscriptions[B]["cancel_at_period_end"] = True
        before = row_state(sub)

        post(api_client, checkout(user, seed="b-ending", plan="team"))

        assert row_state(sub) == before
        txn = Transaction.objects.get(wallet__user=user)
        assert txn.credits_delta == 600 and txn.metadata["stripe_subscription_id"] == B
        assert reviews() == [] and facts["subscription.duplicate_detected"] == []


class TestTheWinnerRule:
    """The rule alone, one branch per case, so a flipped comparison is red."""

    @staticmethod
    def pick(current_plan, incoming_plan, current_created=None, incoming_created=None,
             current_status=None, incoming_status=None):
        kept, rule = services._choose_kept(
            services._Candidate("A", current_plan, current_created, current_status),
            services._Candidate("B", incoming_plan, incoming_created, incoming_status),
        )
        return kept.subscription_id, rule

    @pytest.mark.parametrize("paid", [SubscriptionStatus.ACTIVE, SubscriptionStatus.TRIALING])
    @pytest.mark.parametrize("unpaid", [
        SubscriptionStatus.PAST_DUE, SubscriptionStatus.UNPAID,
        SubscriptionStatus.INCOMPLETE, SubscriptionStatus.PAUSED,
    ])
    def test_a_paid_subscription_beats_an_unpaid_one_before_the_price(self, paid, unpaid):
        older, newer = at(T), at(T + 1)
        # The unpaid one is dearer and newer: every later rule would keep it.
        assert self.pick("pro", "team", older, newer, paid, unpaid) == ("A", "paid_over_unpaid")
        assert self.pick("team", "pro", newer, older, unpaid, paid) == ("B", "paid_over_unpaid")
        # Unknown plan and other currency do not outrank it either.
        assert self.pick("legacy", "team", older, newer, paid, unpaid) == ("A", "paid_over_unpaid")
        assert self.pick("pro_eur", "pro", older, newer, paid, unpaid) == ("A", "paid_over_unpaid")

    def test_two_paid_or_two_unpaid_go_on_to_the_price(self):
        assert self.pick("team", "pro", None, None, SubscriptionStatus.ACTIVE,
                         SubscriptionStatus.TRIALING) == ("A", "higher_price")
        assert self.pick("team", "pro", None, None, SubscriptionStatus.PAST_DUE,
                         SubscriptionStatus.UNPAID) == ("A", "higher_price")
        assert self.pick("pro", "team", None, None, None,
                         SubscriptionStatus.PAST_DUE) == ("B", "higher_price")

    def test_the_higher_price_stays_whichever_side_it_is_on(self):
        assert self.pick("pro", "team") == ("B", "higher_price")
        assert self.pick("team", "pro") == ("A", "higher_price")

    def test_equal_prices_keep_the_newer(self):
        older, newer = at(T), at(T + 1)
        assert self.pick("pro", "pro", older, newer) == ("B", "equal_price_newer")
        assert self.pick("pro", "pro", newer, older) == ("A", "equal_price_newer")

    def test_an_unknown_age_counts_the_incoming_one_as_newer(self):
        assert self.pick("pro", "pro") == ("B", "equal_price_newer")
        assert self.pick("pro", "pro", at(T), None) == ("B", "equal_price_newer")
        assert self.pick("pro", "pro", at(T), at(T)) == ("B", "equal_price_newer")

    def test_other_currencies_keep_the_newer_not_the_bigger_number(self):
        older, newer = at(T), at(T + 1)
        # 1500 USD against 1000 EUR: the numbers are not compared.
        assert self.pick("pro", "pro_eur", older, newer) == ("B", "other_currency_newer")
        assert self.pick("pro_eur", "pro", newer, older) == ("A", "other_currency_newer")

    def test_an_unknown_plan_loses(self):
        assert self.pick("legacy", "starter") == ("B", "unknown_plan_loses")
        assert self.pick("starter", "legacy") == ("A", "unknown_plan_loses")

    def test_both_unknown_keep_the_newer(self):
        assert self.pick("legacy", "gone", at(T), at(T + 1)) == ("B", "both_plans_unknown")
        assert self.pick("legacy", "gone", at(T + 1), at(T)) == ("A", "both_plans_unknown")


# ─── The cancel is durable ──────────────────────────────────


@pytest.mark.django_db
class TestTheCancelIsRetried:
    def test_a_failed_cancel_with_no_loser_event_is_made_by_the_job(
        self, api_client, user, django_capture_on_commit_callbacks
    ):
        two_renewing(user, row_plan="pro")
        STATE.cancel_failures = 1

        with django_capture_on_commit_callbacks(execute=True):
            post(api_client, checkout(user, seed="cancel-fails", plan="team"))
        assert STATE.ops("cancel") == [A]
        assert reviews(DUP_CANCELLED) == []

        assert settle_plan_checkouts() == {services.SETTLE_CANCELLED: 1}
        assert STATE.ops("cancel") == [A, A]
        assert STATE.subscriptions[A]["cancel_at_period_end"] is True
        assert reviews(DUP_CANCELLED) == [A]

        assert settle_plan_checkouts() == {}
        assert STATE.ops("cancel") == [A, A]

    def test_a_crash_between_commit_and_cancel_is_caught_by_the_job(self, api_client, user):
        two_renewing(user, row_plan="pro")

        # The after-commit hook never runs (this test does not execute it).
        post(api_client, checkout(user, seed="crash", plan="team"))
        assert STATE.ops("cancel") == []

        assert settle_plan_checkouts() == {services.SETTLE_CANCELLED: 1}
        assert STATE.ops("cancel") == [A]
        assert reviews(DUP_CANCELLED) == [A]

    def test_a_loser_that_already_ended_is_confirmed_without_a_cancel(self, user):
        provider_subscription(A, customer=CUS_A, status="canceled")
        ProviderGrant.objects.create(provider=LOCAL, scope=DUP, external_id=A)

        assert settle_plan_checkouts() == {services.SETTLE_ENDED: 1}
        assert STATE.ops("cancel") == []
        assert reviews(DUP_CANCELLED) == [A]

    def test_an_unreachable_provider_is_retried_next_time(self, user):
        provider_subscription(A, customer=CUS_A)
        ProviderGrant.objects.create(provider=LOCAL, scope=DUP, external_id=A)
        STATE.unavailable = {A}

        assert settle_plan_checkouts() == {services.SETTLE_UNAVAILABLE: 1}
        assert reviews(DUP_CANCELLED) == []
        STATE.unavailable = set()
        assert settle_plan_checkouts() == {services.SETTLE_CANCELLED: 1}

    def test_nothing_to_settle_is_one_query(self, django_assert_num_queries, user):
        ProviderGrant.objects.create(provider=LOCAL, scope=DUP, external_id=A)
        ProviderGrant.objects.create(provider=LOCAL, scope=DUP_CANCELLED, external_id=A)
        with django_assert_num_queries(1):
            assert settle_plan_checkouts() == {}


# ─── A loser the customer resumes is cancelled again ────────


@pytest.mark.django_db
class TestAResumedLoser:
    """A's cancel was confirmed; the customer un-cancels A in the provider's portal."""

    @staticmethod
    def resumed(api_client, user, capture, *, seed):
        two_renewing(user, row_plan="pro")
        with capture(execute=True):
            post(api_client, checkout(user, seed=seed, plan="team"))
        assert reviews(DUP_CANCELLED) == [A] and STATE.ops("cancel") == [A]
        STATE.subscriptions[A]["cancel_at_period_end"] = False

    def test_a_resumed_loser_is_cancelled_again_at_its_renewal(
        self, api_client, user, caplog, django_capture_on_commit_callbacks
    ):
        self.resumed(api_client, user, django_capture_on_commit_callbacks, seed="resume")

        with caplog.at_level("ERROR", logger="stapel_billing.services"):
            with django_capture_on_commit_callbacks(execute=True):
                post(api_client, renewal("resumed-1", sub_id=A))

        assert STATE.ops("cancel") == [A, A], STATE.calls
        assert STATE.subscriptions[A]["cancel_at_period_end"] is True
        assert reviews(DUP_CANCELLED) == [A]
        assert any(A in r.getMessage() and r.levelname == "ERROR" for r in caplog.records)
        row = Transaction.objects.get(metadata__stripe_invoice_id=sid("in", "resumed-1"))
        assert row.credits_delta == 0

    def test_a_resumed_losers_review_is_reopened(
        self, api_client, user, django_capture_on_commit_callbacks
    ):
        self.resumed(api_client, user, django_capture_on_commit_callbacks, seed="reopen")
        services.resolve_duplicate_subscription(A, actor=user, note="overlap refunded")
        assert reviews(DUP_RESOLVED) == [A]

        with django_capture_on_commit_callbacks(execute=True):
            post(api_client, renewal("reopen-1", sub_id=A))

        assert reviews(DUP_RESOLVED) == []

    def test_a_resumed_loser_is_cancelled_again_by_its_own_update(
        self, api_client, user, django_capture_on_commit_callbacks
    ):
        self.resumed(api_client, user, django_capture_on_commit_callbacks, seed="resume-upd")

        with django_capture_on_commit_callbacks(execute=True):
            post(api_client, subscription_event(
                "resume-upd-a", "customer.subscription.updated", sub_id=A,
                customer=CUS_A, status="active", created=T + DAY, user=user, end=A_END,
            ))

        assert STATE.ops("cancel") == [A, A]
        assert reviews(DUP_CANCELLED) == [A]

    def test_a_failed_second_cancel_is_left_to_the_job(
        self, api_client, user, django_capture_on_commit_callbacks
    ):
        self.resumed(api_client, user, django_capture_on_commit_callbacks, seed="resume-fail")
        STATE.cancel_failures = 1

        with django_capture_on_commit_callbacks(execute=True):
            post(api_client, renewal("resume-fail-1", sub_id=A))
        assert STATE.ops("cancel") == [A, A]
        assert reviews(DUP_CANCELLED) == []

        assert settle_plan_checkouts() == {services.SETTLE_CANCELLED: 1}
        assert STATE.ops("cancel") == [A, A, A]
        assert reviews(DUP_CANCELLED) == [A]

    def test_an_event_of_a_loser_that_still_ends_sends_no_second_cancel(
        self, api_client, user, django_capture_on_commit_callbacks
    ):
        two_renewing(user, row_plan="pro")
        with django_capture_on_commit_callbacks(execute=True):
            post(api_client, checkout(user, seed="still-ends", plan="team"))
        fetched = len(STATE.ops("fetch"))

        with django_capture_on_commit_callbacks(execute=True):
            post(api_client, subscription_event(
                "still-ends-a", "customer.subscription.updated", sub_id=A,
                customer=CUS_A, status="active", created=T + DAY, user=user, end=A_END,
            ))

        assert len(STATE.ops("fetch")) == fetched + 1
        assert STATE.ops("cancel") == [A]
        assert reviews(DUP_CANCELLED) == [A]


# ─── A provider that cannot re-read subscriptions ───────────


@pytest.mark.django_db
class TestAProviderThatCannotReadSubscriptions:
    @pytest.fixture(autouse=True)
    def _no_fetch(self, settings):
        settings.STAPEL_BILLING = {**settings.STAPEL_BILLING, "PAYMENT_PROVIDER": NO_FETCH_PATH}
        billing_settings.reload()

    def test_a_purchase_over_a_cancelled_row_is_granted_without_a_review(
        self, api_client, user, facts, django_capture_on_commit_callbacks
    ):
        provider_subscription(A, customer=CUS_A, status="canceled", end=T - 10 * DAY)
        provider_subscription(B, customer=CUS_B, created=T, start=T, end=B_END)
        local_row(user, status=SubscriptionStatus.CANCELLED, end=T - 10 * DAY)
        event = checkout(user, seed="nofetch-again", plan="pro")

        with django_capture_on_commit_callbacks(execute=True):
            post(api_client, event)

        log = StripeWebhookEvent.objects.get(stripe_event_id=event["id"])
        assert log.processed_at is not None and log.error == ""
        sub = Subscription.objects.get(user=user)
        assert (sub.stripe_subscription_id, sub.status) == (B, SubscriptionStatus.ACTIVE)
        assert Transaction.objects.get(wallet__user=user).credits_delta == 300
        assert reviews() == [] and STATE.ops("cancel") == []
        assert facts["subscription.duplicate_detected"] == []

    def test_a_live_row_is_replaced_and_its_subscription_recorded_unmeasured(
        self, api_client, user, facts, notifier, django_capture_on_commit_callbacks
    ):
        two_renewing(user, row_plan="team")
        event = checkout(user, seed="nofetch-live", plan="pro")

        with django_capture_on_commit_callbacks(execute=True):
            post(api_client, event)

        assert StripeWebhookEvent.objects.get(stripe_event_id=event["id"]).processed_at
        sub = Subscription.objects.get(user=user)
        assert (sub.stripe_subscription_id, sub.plan, sub.status) == (
            B, "pro", SubscriptionStatus.ACTIVE,
        )
        txn = Transaction.objects.get(wallet__user=user)
        assert (txn.credits_delta, txn.metadata["duplicate_of"]) == (300, A)
        assert reviews() == [A]
        (fact,) = [e.payload for e in facts["subscription.duplicate_detected"]]
        assert (fact["rule"], fact["kept_subscription_id"], fact["loser_subscription_id"]) == (
            "unmeasured", B, A,
        )
        assert STATE.ops("cancel") == [A] and reviews(DUP_CANCELLED) == [A]
        assert len(notifier.of("billing.duplicate_subscription")) == 1

    def test_the_job_cancels_without_a_measurement(self, user):
        provider_subscription(A, customer=CUS_A)
        ProviderGrant.objects.create(provider=LOCAL, scope=DUP, external_id=A)

        assert settle_plan_checkouts() == {services.SETTLE_CANCELLED: 1}
        assert STATE.ops("cancel") == [A] and reviews(DUP_CANCELLED) == [A]
        assert settle_plan_checkouts() == {}
        assert STATE.ops("cancel") == [A]

    def test_a_confirmed_losers_events_send_no_second_cancel(
        self, api_client, user, django_capture_on_commit_callbacks
    ):
        provider_subscription(A, customer=CUS_A)
        local_row(user, sub_id=B, customer=CUS_B, plan="team")
        ProviderGrant.objects.create(provider=LOCAL, scope=DUP, external_id=A)
        ProviderGrant.objects.create(provider=LOCAL, scope=DUP_CANCELLED, external_id=A)

        with django_capture_on_commit_callbacks(execute=True):
            post(api_client, subscription_event(
                "nofetch-loser", "customer.subscription.updated", sub_id=A,
                customer=CUS_A, status="active", created=T, user=user, end=A_END,
            ))

        assert STATE.ops("cancel") == []


# ─── A known loser keeps charging until the cancel lands ────


@pytest.mark.django_db
class TestRenewalsOfADuplicate:
    def test_a_losers_renewal_is_booked_and_grants_nothing(
        self, api_client, user, facts, django_capture_on_commit_callbacks
    ):
        two_renewing(user, row_plan="pro")
        STATE.cancel_failures = 1
        with django_capture_on_commit_callbacks(execute=True):
            post(api_client, checkout(user, seed="renew-loser", plan="team"))
        balance = Wallet.objects.get(user=user).balance
        facts["payment.completed"].clear()
        assert reviews(DUP_CANCELLED) == []

        post(api_client, renewal("loser-1", sub_id=A))

        row = Transaction.objects.get(metadata__stripe_invoice_id=sid("in", "loser-1"))
        assert (row.type, row.credits_delta, row.amount_cents) == (
            TransactionType.SUBSCRIPTION_BONUS, 0, 1500,
        )
        assert row.metadata["stripe_subscription_id"] == A
        assert row.metadata["duplicate_subscription"] is True
        assert Wallet.objects.get(user=user).balance == balance
        (paid,) = [e.payload for e in facts["payment.completed"]]
        assert paid["transaction_id"] == str(row.id) and paid["amount_cents"] == 1500
        # The renewal's prepare re-sent the cancel that failed after commit.
        assert STATE.ops("cancel") == [A, A]
        assert reviews(DUP_CANCELLED) == [A]
        assert len(facts["subscription.duplicate_detected"]) == 1

        post(api_client, renewal("loser-1", sub_id=A, event_seed="loser-1-twin"))
        assert Transaction.objects.filter(
            metadata__stripe_invoice_id=sid("in", "loser-1")
        ).count() == 1

    def test_an_orphan_from_before_the_upgrade_is_recorded_at_its_renewal(
        self, api_client, user, facts, notifier, django_capture_on_commit_callbacks
    ):
        provider_subscription(A, customer=CUS_A)
        local_row(user, sub_id=B, customer=CUS_B, plan="team")
        # The overwritten subscription's opening bundle still names it.
        services.credit(user=user, credits=300, type=TransactionType.SUBSCRIPTION_BONUS,
                        source=LotSource.SUBSCRIPTION, amount_cents=1500,
                        metadata={"plan": "pro", "stripe_subscription_id": A})

        with django_capture_on_commit_callbacks(execute=True):
            post(api_client, renewal("orphan-1", sub_id=A))

        assert reviews() == [A] and reviews(DUP_CANCELLED) == [A]
        (fact,) = [e.payload for e in facts["subscription.duplicate_detected"]]
        assert (fact["rule"], fact["kept_subscription_id"], fact["loser_plan"]) == (
            "unattached_renewal", B, "pro",
        )
        assert fact["invoice_id"] == sid("in", "orphan-1")
        # Booked without a grant: "everything you paid for was credited" would be untrue.
        assert notifier.of("billing.duplicate_subscription") == []

    def test_an_unattached_renewal_requests_no_letter_and_takes_no_claim(
        self, api_client, user, facts, notifier, caplog, django_capture_on_commit_callbacks
    ):
        provider_subscription(A, customer=CUS_A)
        local_row(user, sub_id=B, customer=CUS_B, plan="team", status=SubscriptionStatus.CANCELLED)
        services.credit(user=user, credits=300, type=TransactionType.SUBSCRIPTION_BONUS,
                        source=LotSource.SUBSCRIPTION, amount_cents=1500,
                        metadata={"plan": "pro", "stripe_subscription_id": A})

        with caplog.at_level("ERROR", logger="stapel_billing.services"):
            with django_capture_on_commit_callbacks(execute=True):
                post(api_client, renewal("orphan-no-kept", sub_id=A))

        (fact,) = [e.payload for e in facts["subscription.duplicate_detected"]]
        assert fact["rule"] == "unattached_renewal"
        assert notifier.of("billing.duplicate_subscription") == []
        assert not ProviderGrant.objects.filter(
            provider="notify", scope="notify_duplicate_subscription"
        ).exists()
        assert reviews() == [A]
        assert any(A in r.getMessage() for r in caplog.records if r.levelname == "ERROR")

    def test_an_orphan_found_by_its_metadata_is_booked_for_its_buyer(self, api_client, user):
        provider_subscription(A, customer=CUS_A)
        local_row(user, sub_id=B, customer=CUS_B, plan="team")

        post(api_client, renewal("orphan-meta", sub_id=A, user=user))

        row = Transaction.objects.get(metadata__stripe_invoice_id=sid("in", "orphan-meta"))
        assert row.wallet.user_id == user.id and row.credits_delta == 0
        assert reviews() == [A]

    def test_a_late_payment_of_a_subscription_adopted_over_is_booked_not_recorded(
        self, api_client, user, facts, notifier, django_capture_on_commit_callbacks
    ):
        provider_subscription(A, customer=CUS_A, status="canceled", end=T - 10 * DAY)
        provider_subscription(B, customer=CUS_B, created=T, start=T, end=B_END)
        local_row(user, status=SubscriptionStatus.CANCELLED, end=T - 10 * DAY)
        services.credit(user=user, credits=300, type=TransactionType.SUBSCRIPTION_BONUS,
                        source=LotSource.SUBSCRIPTION, amount_cents=1500,
                        metadata={"plan": "pro", "stripe_subscription_id": A})
        post(api_client, checkout(user, seed="late-inv", plan="pro"))
        assert Subscription.objects.get(user=user).stripe_subscription_id == B
        facts["payment.completed"].clear()

        with django_capture_on_commit_callbacks(execute=True):
            post(api_client, renewal("late-a", sub_id=A))

        row = Transaction.objects.get(metadata__stripe_invoice_id=sid("in", "late-a"))
        assert (row.credits_delta, row.amount_cents) == (0, 1500)
        (paid,) = [e.payload for e in facts["payment.completed"]]
        assert paid["transaction_id"] == str(row.id)
        assert reviews() == [] and STATE.ops("cancel") == []
        assert facts["subscription.duplicate_detected"] == []
        assert notifier.of("billing.duplicate_subscription") == []

    def test_an_orphan_renewal_that_cannot_be_measured_is_redelivered(
        self, api_client, user
    ):
        provider_subscription(A, customer=CUS_A)
        local_row(user, sub_id=B, customer=CUS_B, plan="team")
        services.credit(user=user, credits=300, type=TransactionType.SUBSCRIPTION_BONUS,
                        source=LotSource.SUBSCRIPTION, amount_cents=1500,
                        metadata={"plan": "pro", "stripe_subscription_id": A})
        STATE.unavailable = {A}
        event = renewal("orphan-unavailable", sub_id=A)

        post(api_client, event, status=500)

        assert not Transaction.objects.filter(
            metadata__stripe_invoice_id=sid("in", "orphan-unavailable")
        ).exists()
        assert reviews() == []
        STATE.unavailable = set()
        post(api_client, event)
        assert reviews() == [A]

    def test_a_renewal_nobody_can_place_keeps_todays_error(self, api_client, user, caplog):
        with caplog.at_level("ERROR", logger="stapel_billing.services"):
            post(api_client, renewal("nobody", sub_id=A))
        assert not Transaction.objects.exists() and reviews() == []
        assert any("renewal grant is NOT made" in r.getMessage() for r in caplog.records)


# ─── Refunds of a duplicate's payments open no debt ─────────


def _refund(seed, *, invoice, amount, refunded):
    return {
        "id": sid("evt", f"refund:{seed}"),
        "type": "charge.refunded",
        "created": T + 2 * DAY,
        "data": {"object": {
            "id": sid("ch", seed),
            "object": "charge",
            "amount": amount,
            "amount_refunded": refunded,
            "currency": "usd",
            "invoice": invoice,
            "payment_intent": sid("pi", seed),
        }},
    }


def _dispute(seed, *, invoice, closed=None):
    obj = {
        "id": sid("dp", seed),
        "object": "dispute",
        "amount": 1500,
        "currency": "usd",
        "charge": sid("ch", seed),
        "invoice": invoice,
    }
    if closed:
        obj["status"] = closed
    kind = "closed" if closed else "created"
    return {
        "id": sid("evt", f"dispute-{kind}:{seed}"),
        "type": f"charge.dispute.{kind}",
        "created": T + 3 * DAY,
        "data": {"object": obj},
    }


@pytest.mark.django_db
class TestRefundsOfADuplicate:
    @staticmethod
    def _spend(user, credits):
        services.debit(user=user, credits=credits, type=TransactionType.AI_CHARGE,
                       description="usage")

    def test_a_refund_of_the_losers_payment_forgives_what_was_spent(self, api_client, user):
        two_renewing(user, row_plan="team")
        post(api_client, checkout(user, seed="refund-loser", plan="pro",
                                  invoice=sid("in", "refund-loser")))
        assert reviews() == [B]
        self._spend(user, 200)

        post(api_client, _refund("loser", invoice=sid("in", "refund-loser"),
                                 amount=1500, refunded=1500))

        assert not CreditDebt.objects.exists()
        clawback = Transaction.objects.get(type=TransactionType.REFUND)
        assert clawback.credits_delta == -100
        assert clawback.metadata["forgiven_spent"] == 200
        assert clawback.metadata["forgiven_reason"] == "duplicate_subscription"
        assert clawback.metadata["outstanding"] == 0
        assert Wallet.objects.get(user=user).balance == 0

    def test_a_refund_of_the_kept_subscriptions_first_payment_opens_the_debt(
        self, api_client, user
    ):
        two_renewing(user, row_plan="pro")
        post(api_client, checkout(user, seed="refund-kept", plan="team",
                                  invoice=sid("in", "refund-kept")))
        assert reviews() == [A]
        self._spend(user, 200)

        post(api_client, _refund("kept", invoice=sid("in", "refund-kept"),
                                 amount=2500, refunded=2500))

        assert CreditDebt.objects.get().credits_outstanding == 200

    def test_the_same_refund_on_an_ordinary_subscription_opens_the_debt(
        self, api_client, user
    ):
        post(api_client, checkout(user, seed="refund-plain", plan="pro",
                                  invoice=sid("in", "refund-plain")))
        self._spend(user, 200)

        post(api_client, _refund("plain", invoice=sid("in", "refund-plain"),
                                 amount=1500, refunded=1500))

        assert CreditDebt.objects.get().credits_outstanding == 200

    def test_a_person_can_record_an_older_orphan_before_refunding_it(self, api_client, user):
        local_row(user, sub_id=B, customer=CUS_B, plan="team")
        services.credit(
            user=user, credits=300, type=TransactionType.SUBSCRIPTION_BONUS,
            source=LotSource.SUBSCRIPTION, amount_cents=1500,
            metadata={"plan": "pro", "stripe_subscription_id": A,
                      "stripe_invoice_id": sid("in", "older")},
        )
        self._spend(user, 200)

        assert services.record_duplicate_subscription(
            A, actor=user, note="found by the report"
        )
        assert services.record_duplicate_subscription(A, actor=user) is False
        post(api_client, _refund("older", invoice=sid("in", "older"),
                                 amount=1500, refunded=1500))

        assert not CreditDebt.objects.exists()

    def test_a_dispute_of_the_losers_payment_forgives_what_was_spent(
        self, api_client, user
    ):
        two_renewing(user, row_plan="team")
        post(api_client, checkout(user, seed="dispute-loser", plan="pro",
                                  invoice=sid("in", "dispute-loser")))
        assert reviews() == [B]
        self._spend(user, 200)

        post(api_client, _dispute("loser", invoice=sid("in", "dispute-loser")))

        assert not CreditDebt.objects.exists()
        clawback = Transaction.objects.get(type=TransactionType.REFUND)
        assert clawback.credits_delta == -100
        assert clawback.metadata["forgiven_spent"] == 200
        assert clawback.metadata["forgiven_reason"] == "duplicate_subscription"
        assert Wallet.objects.get(user=user).balance == 0

        post(api_client, _dispute("loser", invoice=sid("in", "dispute-loser"),
                                  closed="won"))
        assert not CreditDebt.objects.exists()
        assert Wallet.objects.get(user=user).balance == 100

    def test_the_same_dispute_on_an_ordinary_subscription_opens_the_debt(
        self, api_client, user
    ):
        post(api_client, checkout(user, seed="dispute-plain", plan="pro",
                                  invoice=sid("in", "dispute-plain")))
        self._spend(user, 200)

        post(api_client, _dispute("plain", invoice=sid("in", "dispute-plain")))

        assert CreditDebt.objects.get().credits_outstanding == 200


@pytest.mark.django_db
class TestThePersonsWord:
    def test_a_subscription_a_row_names_cannot_be_recorded(self, user):
        local_row(user)
        with pytest.raises(ValueError):
            services.record_duplicate_subscription(A, actor="ops")

    def test_resolving_needs_a_recorded_duplicate_and_an_actor(self, user):
        with pytest.raises(ValueError):
            services.resolve_duplicate_subscription(A, actor="ops")
        services.record_duplicate_subscription(A, actor="ops")
        with pytest.raises(ValueError):
            services.resolve_duplicate_subscription(A, actor="")
        assert services.resolve_duplicate_subscription(A, actor="ops", note="refunded")
        assert services.resolve_duplicate_subscription(A, actor="ops") is False
        assert reviews(DUP_RESOLVED) == [A]

    def test_the_actor_is_logged_by_id_never_by_e_mail(self, user, caplog):
        with caplog.at_level("INFO", logger="stapel_billing.services"):
            services.record_duplicate_subscription(A, actor=user, note="found by the report")
            services.resolve_duplicate_subscription(A, actor=user.pk, note="refunded")

        lines = [r.getMessage() for r in caplog.records if A in r.getMessage()]
        assert len(lines) == 2
        assert all(str(user.pk) in line and user.email not in line for line in lines)
        with pytest.raises(ValueError):
            services.record_duplicate_subscription(B, actor=user.email)
        assert reviews() == [A]


# ─── Checks and the schedule ────────────────────────────────


@pytest.mark.django_db
class TestChecksAndSchedule:
    def test_w112_counts_reviews_nobody_resolved(self):
        from stapel_billing.checks import check_duplicate_subscription_reviews

        assert check_duplicate_subscription_reviews(None, databases=["default"]) == []
        services.record_duplicate_subscription(A, actor="ops")
        services.record_duplicate_subscription(B, actor="ops")
        services.resolve_duplicate_subscription(B, actor="ops")
        (warning,) = check_duplicate_subscription_reviews(None, databases=["default"])
        assert warning.id == "stapel_billing.W112"
        assert "has 1 duplicate" in warning.msg

    def test_w112_does_not_run_without_a_database(self):
        from stapel_billing.checks import check_duplicate_subscription_reviews

        services.record_duplicate_subscription(A, actor="ops")
        assert check_duplicate_subscription_reviews(None) == []

    def test_the_entry_follows_an_explicit_argument(self):
        from stapel_billing.tasks import (
            SETTLE_PLAN_CHECKOUTS_BEAT_ENTRY,
            SETTLE_PLAN_CHECKOUTS_TASK_NAME,
            get_billing_beat_schedule,
        )

        with_entry = get_billing_beat_schedule(plan_checkouts=True)
        assert with_entry[SETTLE_PLAN_CHECKOUTS_BEAT_ENTRY]["task"] == SETTLE_PLAN_CHECKOUTS_TASK_NAME
        assert SETTLE_PLAN_CHECKOUTS_BEAT_ENTRY not in get_billing_beat_schedule(
            plan_checkouts=False
        )

    def test_the_entry_needs_a_configured_provider_and_credit_purchases(self, settings):
        from stapel_billing.tasks import _plan_checkouts_scheduled

        assert _plan_checkouts_scheduled() is True  # this module's provider
        settings.STAPEL_BILLING = {**settings.STAPEL_BILLING, "BILLING_CREDIT_PURCHASES": False}
        billing_settings.reload()
        assert _plan_checkouts_scheduled() is False
        settings.STAPEL_BILLING = {**settings.STAPEL_BILLING, "PAYMENT_PROVIDER": None,
                                   "BILLING_CREDIT_PURCHASES": True}
        billing_settings.reload()
        assert _plan_checkouts_scheduled() is False

    def test_a_host_that_sells_no_plans_gets_no_entry_and_no_w113(self, settings):
        from stapel_billing.checks import check_plan_checkouts_are_settled
        from stapel_billing.tasks import (
            SETTLE_PLAN_CHECKOUTS_BEAT_ENTRY,
            _plan_checkouts_scheduled,
            get_billing_beat_schedule,
        )

        settings.STAPEL_BILLING = {**settings.STAPEL_BILLING, "PLANS": []}
        billing_settings.reload()
        assert _plan_checkouts_scheduled() is False
        assert SETTLE_PLAN_CHECKOUTS_BEAT_ENTRY not in get_billing_beat_schedule()
        settings.CELERY_BEAT_SCHEDULE = {"other": {"task": "myapp.noop"}}
        assert check_plan_checkouts_are_settled(None) == []

    def test_in_a_settings_module_the_entry_is_included(self, monkeypatch):
        from django.conf import LazySettings

        from stapel_billing.tasks import SETTLE_PLAN_CHECKOUTS_BEAT_ENTRY, get_billing_beat_schedule

        monkeypatch.setattr(LazySettings, "configured", property(lambda self: False))
        assert SETTLE_PLAN_CHECKOUTS_BEAT_ENTRY in get_billing_beat_schedule()

    def test_w113_fires_for_a_beat_host_selling_plans_without_the_entry(self, settings):
        from stapel_billing.checks import check_plan_checkouts_are_settled
        from stapel_billing.tasks import get_billing_beat_schedule

        settings.CELERY_BEAT_SCHEDULE = {"other": {"task": "myapp.noop"}}
        assert [w.id for w in check_plan_checkouts_are_settled(None)] == ["stapel_billing.W113"]
        settings.CELERY_BEAT_SCHEDULE = get_billing_beat_schedule()
        assert check_plan_checkouts_are_settled(None) == []
        settings.CELERY_BEAT_SCHEDULE = {}
        assert check_plan_checkouts_are_settled(None) == []
