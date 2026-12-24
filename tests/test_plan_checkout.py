"""A plan checkout: the refusal, the lease and the open-session rows.

MODULE.md, "Plan checkout". A caller whose subscription will renew is
refused with ``409 error.409.plan_not_purchasable`` before the provider's
checkout is asked; a subscription that will not renew, or one that cannot
be measured, is never refused. One request at a time creates a session per
user (the lease), and the session it opened is recorded so that the next
request expires it before creating another.

No real provider is called: ``CheckoutProvider`` answers from ``STATE``.
"""
import json
import logging
from datetime import timedelta

import pytest
from django.db import connections, router, transaction
from django.utils import timezone

from stapel_billing import services
from stapel_billing.conf import billing_settings
from stapel_billing.models import (
    CompPeriod,
    ProviderGrant,
    Subscription,
    Transaction,
)
from stapel_billing.providers.base import PaymentProvider, ProviderUnavailable

from .stripe_ids import sid
from .test_webhooks import WEBHOOK_URL

CHECKOUT_URL = "/billing/api/checkout"
REFUSED = "error.409.plan_not_purchasable"

#: The rows as stored: literal values, so this module also collects against
#: a release that has no such constants.
LOCAL = "local"
LEASE = "plan_checkout"
SESSION = "plan_checkout_session"

#: A session row outlives the session's lifetime by this much (seconds).
GRACE = 600

#: The default ``CHECKOUT_LEASE_SECONDS``: above one provider call's worst
#: case with the SDK's own retries (3 x 80 s at stripe-python 11).
LEASE_SECONDS = 300

SUB = sid("sub", "checkout-row")
CUS = sid("cus", "checkout-row")


def _open_transaction() -> bool:
    """A transaction other than the test case's own is open on the ledger."""
    conn = connections[router.db_for_write(Subscription)]
    if any(not getattr(b, "_from_testcase", False) for b in conn.atomic_blocks):
        return True
    return not conn.in_atomic_block and not conn.get_autocommit()


# ─── The provider ───────────────────────────────────────────


class _State:
    def __init__(self):
        self.reset()

    def reset(self):
        self.creates = []
        self.expires = []
        self.fetches = []
        self.expire_answers = {}
        self.subscriptions = {}
        self.unavailable = set()
        self.on_create = None
        self.on_expire = None
        self.session_ids = []
        self.leases_seen = []

    def next_session(self):
        session = sid("cs", f"plan-checkout-{len(self.session_ids)}")
        self.session_ids.append(session)
        return session


STATE = _State()


class CheckoutProvider(PaymentProvider):
    """Declares ``checkout_session_options``; records every call."""

    name = "checkout-test"
    checkout_session_options = True

    def create_checkout_session(self, *, user, package, plan, success_url, cancel_url,
                                **options):
        STATE.creates.append({
            "user": user, "package": package, "plan": plan,
            "success_url": success_url, "cancel_url": cancel_url,
            "options": options, "in_transaction": _open_transaction(),
        })
        STATE.leases_seen.append(list(ProviderGrant.objects.filter(
            provider=LOCAL, scope=LEASE).values_list("id", flat=True)))
        if STATE.on_create is not None:
            STATE.on_create()
        session = STATE.next_session()
        return f"https://checkout.test/{session}", session

    def expire_checkout_session(self, session_id):
        STATE.expires.append((session_id, _open_transaction()))
        if STATE.on_expire is not None:
            STATE.on_expire(session_id)
        answer = STATE.expire_answers.get(session_id, "expired")
        if answer == "unreachable":
            raise ProviderUnavailable("timed out")
        return answer

    def fetch_subscription(self, subscription_id):
        STATE.fetches.append(subscription_id)
        if subscription_id in STATE.unavailable:
            raise ConnectionError("provider timed out")
        obj = STATE.subscriptions.get(subscription_id)
        return json.loads(json.dumps(obj)) if obj is not None else None

    def create_portal_session(self, *, customer_id, return_url):
        return "https://checkout.test/portal"

    def cancel_subscription(self, subscription_id):
        raise AssertionError("a checkout never cancels a subscription")

    def verify_webhook(self, payload, signature):
        return json.loads(payload)


class StrictProvider(PaymentProvider):
    """The five keywords of the abstract signature and nothing else."""

    name = "strict-test"

    def create_checkout_session(self, *, user, package, plan, success_url, cancel_url):
        STATE.creates.append({"plan": plan, "package": package, "options": {}})
        session = STATE.next_session()
        return f"https://checkout.test/{session}", session

    def create_portal_session(self, *, customer_id, return_url):
        return "https://checkout.test/portal"

    def cancel_subscription(self, subscription_id):
        raise AssertionError("a checkout never cancels a subscription")

    def verify_webhook(self, payload, signature):
        return json.loads(payload)


def _path(cls):
    return f"{cls.__module__}.{cls.__qualname__}"


@pytest.fixture(autouse=True)
def provider(settings):
    STATE.reset()
    settings.STAPEL_BILLING = {
        **getattr(settings, "STAPEL_BILLING", {}),
        "PAYMENT_PROVIDER": _path(CheckoutProvider),
    }
    billing_settings.reload()
    yield STATE
    billing_settings.reload()


@pytest.fixture
def strict_provider(settings):
    settings.STAPEL_BILLING = {
        **settings.STAPEL_BILLING, "PAYMENT_PROVIDER": _path(StrictProvider),
    }
    billing_settings.reload()
    return STATE


# ─── Builders ───────────────────────────────────────────────


def row(user, *, status="active", plan="pro", cancel_at_period_end=False,
        period_end=timedelta(days=20), sub_id=SUB):
    end = None if period_end is None else timezone.now() + period_end
    return Subscription.objects.create(
        user=user, plan=plan, status=status, stripe_subscription_id=sub_id,
        stripe_customer_id=CUS, cancel_at_period_end=cancel_at_period_end,
        current_period_end=end,
    )


def measured(sub_id=SUB, *, status="active", cancel_at_period_end=False):
    STATE.subscriptions[sub_id] = {
        "id": sub_id, "customer": CUS, "status": status,
        "cancel_at_period_end": cancel_at_period_end,
        "current_period_end": int((timezone.now() + timedelta(days=20)).timestamp()),
    }


def buy(client, plan="pro", **body):
    return client.post(CHECKOUT_URL, {"plan": plan, **body}, format="json")


def rows(scope):
    return list(ProviderGrant.objects.filter(provider=LOCAL, scope=scope)
                .order_by("created_at").values_list("external_id", flat=True))


def row_state(sub):
    return Subscription.objects.filter(pk=sub.pk).values().get()


def session_row(user, session_id):
    return f"{user.pk}:{session_id}"


def assert_refused(resp, *, reason, resolution, status, plan="pro"):
    assert resp.status_code == 409, resp.content
    body = resp.json()
    assert body["localizable_error"] == REFUSED
    params = body["params"]
    assert set(params) == {"reason", "plan", "status", "current_period_end", "resolution"}
    assert params["reason"] == reason
    assert params["resolution"] == resolution
    assert params["plan"] == plan
    assert params["status"] == status
    return params


# ─── The refusal ────────────────────────────────────────────


@pytest.mark.django_db
class TestARenewingSubscriberIsRefused:
    def test_409_with_every_param_and_no_provider_call(self, authed_client, user):
        sub = row(user)
        before = row_state(sub)

        resp = buy(authed_client, "team")

        params = assert_refused(resp, reason="subscription_active", resolution="none",
                                status="active", plan="team")
        assert params["current_period_end"] == sub.current_period_end.isoformat()
        assert STATE.creates == [] and STATE.expires == [] and STATE.fetches == []
        assert row_state(sub) == before
        assert ProviderGrant.objects.count() == 0

    def test_trialing_is_trusted_without_a_provider_call(self, authed_client, user):
        row(user, status="trialing")
        assert_refused(buy(authed_client), reason="subscription_active",
                       resolution="none", status="trialing")
        assert STATE.fetches == [] and STATE.creates == []

    def test_the_service_refuses_too(self, user):
        row(user)
        with pytest.raises(services.PlanCheckoutRefused) as refused:
            services.create_checkout_session(
                user=user, package=None, plan="pro",
                success_url="https://app.example/ok", cancel_url="https://app.example/no",
            )
        assert refused.value.params["reason"] == "subscription_active"
        assert STATE.creates == []


@pytest.mark.django_db
class TestNotRefused:
    def test_a_package_by_a_subscriber(self, authed_client, user):
        row(user)
        resp = authed_client.post(CHECKOUT_URL, {"package": "starter"}, format="json")
        assert resp.status_code == 200
        assert len(STATE.creates) == 1 and STATE.creates[0]["options"] == {}
        assert not ProviderGrant.objects.exclude(scope="package_checkout_session").exists()

    def test_a_subscription_set_to_end_at_its_period_end(self, authed_client, user):
        row(user, cancel_at_period_end=True)
        assert buy(authed_client).status_code == 200
        assert STATE.fetches == [] and len(STATE.creates) == 1

    @pytest.mark.parametrize("status", ["cancelled", "incomplete_expired"])
    def test_an_ended_subscription(self, authed_client, user, status):
        row(user, status=status)
        assert buy(authed_client).status_code == 200
        assert STATE.fetches == [] and len(STATE.creates) == 1

    def test_a_free_row(self, authed_client, user):
        Subscription.objects.create(user=user)
        assert buy(authed_client).status_code == 200

    def test_no_row_at_all(self, authed_client, user):
        assert buy(authed_client).status_code == 200
        assert Subscription.objects.filter(user=user).count() == 1

    def test_a_comp_period_alone(self, authed_client, user):
        sub = Subscription.objects.create(user=user)
        CompPeriod.objects.create(
            subscription=sub, plan="pro", reason="support",
            starts_at=timezone.now() - timedelta(days=1),
            ends_at=timezone.now() + timedelta(days=10),
        )
        assert buy(authed_client).status_code == 200

    def test_a_paid_plan_row_without_a_provider_subscription(self, authed_client, user):
        row(user, sub_id="")
        assert buy(authed_client).status_code == 200
        assert STATE.fetches == []


@pytest.mark.django_db
class TestStatesThatAreMeasuredFirst:
    @pytest.mark.parametrize("local", ["past_due", "unpaid", "paused", "incomplete"])
    def test_measured_ended_proceeds_and_the_row_is_not_rewritten(
        self, authed_client, user, local
    ):
        sub = row(user, status=local)
        measured(status="canceled")
        before = row_state(sub)
        assert buy(authed_client).status_code == 200
        assert STATE.fetches == [SUB] and len(STATE.creates) == 1
        assert row_state(sub) == before

    def test_measured_set_to_end_proceeds(self, authed_client, user):
        row(user, status="past_due")
        measured(status="past_due", cancel_at_period_end=True)
        assert buy(authed_client).status_code == 200

    @pytest.mark.parametrize("local", ["past_due", "unpaid"])
    def test_measured_past_due_is_refused_with_a_way_out(self, authed_client, user, local):
        sub = row(user, status=local)
        measured(status="past_due")
        before = row_state(sub)
        assert_refused(buy(authed_client), reason="payment_past_due",
                       resolution="manage_payment", status="past_due")
        assert STATE.creates == [] and row_state(sub) == before
        assert ProviderGrant.objects.count() == 0

    def test_measured_past_due_without_a_customer_is_told_to_cancel_first(
        self, authed_client, user
    ):
        sub = row(user, status="past_due")
        Subscription.objects.filter(pk=sub.pk).update(stripe_customer_id="")
        measured(status="unpaid")
        assert_refused(buy(authed_client), reason="payment_past_due",
                       resolution="cancel_first", status="unpaid")

    def test_a_period_end_in_the_past_is_measured(self, authed_client, user):
        row(user, period_end=timedelta(days=-2))
        measured(status="canceled")
        assert buy(authed_client).status_code == 200
        assert STATE.fetches == [SUB]

    def test_a_missing_period_end_is_measured_and_a_renewing_one_refused(
        self, authed_client, user
    ):
        row(user, period_end=None)
        measured(status="active")
        assert_refused(buy(authed_client), reason="subscription_active",
                       resolution="none", status="active")
        assert STATE.fetches == [SUB]

    def test_an_unknown_measured_status_is_refused_as_before_with_one_error(
        self, authed_client, user, caplog
    ):
        row(user, status="past_due")
        measured(status="a_status_from_the_future")
        with caplog.at_level(logging.WARNING, logger="stapel_billing"):
            assert_refused(buy(authed_client), reason="payment_past_due",
                           resolution="manage_payment", status="a_status_from_the_future")
        errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert len(errors) == 1
        message = errors[0].getMessage()
        assert "a_status_from_the_future" in message and SUB in message
        assert STATE.creates == [] and STATE.fetches == [SUB]

    def test_an_unknown_measured_status_set_to_end_proceeds_with_one_error(
        self, authed_client, user, caplog
    ):
        row(user, status="past_due")
        measured(status="a_status_from_the_future", cancel_at_period_end=True)
        with caplog.at_level(logging.WARNING, logger="stapel_billing"):
            assert buy(authed_client).status_code == 200
        assert len([r for r in caplog.records if r.levelno >= logging.ERROR]) == 1
        assert len(STATE.creates) == 1

    def test_unavailable_proceeds(self, authed_client, user):
        row(user, status="past_due")
        STATE.unavailable.add(SUB)
        assert buy(authed_client).status_code == 200
        assert len(STATE.creates) == 1

    def test_missing_proceeds_with_a_warning(self, authed_client, user, caplog):
        sub = row(user, status="past_due")
        before = row_state(sub)
        with caplog.at_level(logging.WARNING, logger="stapel_billing.services"):
            assert buy(authed_client).status_code == 200
        assert any("missing" in r.getMessage() and SUB in r.getMessage()
                   for r in caplog.records)
        assert row_state(sub) == before

    def test_a_provider_that_cannot_measure_proceeds(self, authed_client, user, settings):
        settings.STAPEL_BILLING = {
            **settings.STAPEL_BILLING, "PAYMENT_PROVIDER": _path(StrictProvider),
        }
        billing_settings.reload()
        row(user, status="past_due")
        assert buy(authed_client).status_code == 200
        assert len(STATE.creates) == 1

    @pytest.mark.parametrize("outcome", ["unsupported", "something-new"])
    def test_any_other_outcome_proceeds(self, authed_client, user, monkeypatch, outcome):
        row(user, status="past_due")
        monkeypatch.setattr(
            services, "measure_subscription",
            lambda ref: services.SubscriptionMeasurement(str(ref), outcome),
        )
        assert buy(authed_client).status_code == 200
        assert len(STATE.creates) == 1


# ─── The lease ──────────────────────────────────────────────


@pytest.mark.django_db
class TestTheLease:
    def test_a_fresh_lease_refuses_with_retry_after(self, authed_client, user):
        ProviderGrant.objects.create(provider=LOCAL, scope=LEASE, external_id=str(user.pk))
        resp = buy(authed_client)
        assert_refused(resp, reason="checkout_in_progress", resolution="retry",
                       status=None)
        assert LEASE_SECONDS - 5 <= int(resp["Retry-After"]) <= LEASE_SECONDS + 1
        assert STATE.creates == []
        assert rows(LEASE) == [str(user.pk)]

    def test_the_default_lease_outlasts_one_sdk_call(self, settings):
        from stapel_billing.conf import DEFAULTS

        assert DEFAULTS["CHECKOUT_LEASE_SECONDS"] == LEASE_SECONDS
        assert services._plan_checkout_lease_seconds() == LEASE_SECONDS
        settings.STAPEL_BILLING = {**settings.STAPEL_BILLING, "CHECKOUT_LEASE_SECONDS": None}
        billing_settings.reload()
        assert services._plan_checkout_lease_seconds() == LEASE_SECONDS

    def test_a_lease_younger_than_the_default_still_refuses(self, authed_client, user):
        held = ProviderGrant.objects.create(
            provider=LOCAL, scope=LEASE, external_id=str(user.pk))
        ProviderGrant.objects.filter(pk=held.pk).update(
            created_at=timezone.now() - timedelta(seconds=LEASE_SECONDS - 30))
        resp = buy(authed_client)
        assert_refused(resp, reason="checkout_in_progress", resolution="retry",
                       status=None)
        assert 1 <= int(resp["Retry-After"]) <= 31
        assert STATE.creates == []

    def test_a_stale_lease_is_collected(self, authed_client, user):
        stale = ProviderGrant.objects.create(
            provider=LOCAL, scope=LEASE, external_id=str(user.pk))
        ProviderGrant.objects.filter(pk=stale.pk).update(
            created_at=timezone.now() - timedelta(seconds=LEASE_SECONDS + 1))
        assert buy(authed_client).status_code == 200
        assert len(STATE.creates) == 1
        assert rows(LEASE) == []

    def test_the_intent_key_is_stored_before_the_provider_is_asked(
        self, authed_client, user
    ):
        assert buy(authed_client).status_code == 200
        (lease_id,) = STATE.leases_seen[0]
        options = STATE.creates[0]["options"]
        key = options["idempotence_key"]
        assert key.startswith(f"plan-checkout:{lease_id}:")
        assert set(options) == {"idempotence_key", "expires_in_seconds"}
        assert rows(LEASE) == []

    def test_the_key_carries_the_request_parameters(self, authed_client, user, settings):
        settings.STAPEL_BILLING = {
            **settings.STAPEL_BILLING,
            "REDIRECT_ALLOWED_ORIGINS": ["https://app.example"],
        }
        billing_settings.reload()
        assert buy(authed_client, success_url="https://app.example/a").status_code == 200
        assert buy(authed_client, success_url="https://app.example/b").status_code == 200
        assert buy(authed_client, "team", success_url="https://app.example/b").status_code == 200
        hashes = [c["options"]["idempotence_key"].rsplit(":", 1)[1] for c in STATE.creates]
        leases = [c["options"]["idempotence_key"].split(":")[1] for c in STATE.creates]
        assert len(set(hashes)) == 3
        assert len(set(leases)) == 3

    def test_a_failed_create_releases_the_lease(self, authed_client, user):
        def boom():
            raise RuntimeError("provider exploded")

        STATE.on_create = boom
        with pytest.raises(RuntimeError):
            buy(authed_client)
        assert rows(LEASE) == [] and rows(SESSION) == []
        STATE.on_create = None
        assert buy(authed_client).status_code == 200


# ─── Open sessions: expire, then create ─────────────────────


@pytest.mark.django_db
class TestOpenSessions:
    def test_the_session_is_recorded_and_the_next_request_expires_it(
        self, authed_client, user
    ):
        first = buy(authed_client)
        assert first.status_code == 200
        old = first.json()["session_id"]
        assert rows(SESSION) == [session_row(user, old)]

        second = buy(authed_client)
        assert second.status_code == 200
        new = second.json()["session_id"]
        assert STATE.expires == [(old, False)]
        assert rows(SESSION) == [session_row(user, new)]

    def test_already_expired_is_deleted(self, authed_client, user):
        old = buy(authed_client).json()["session_id"]
        STATE.expire_answers[old] = "already_expired"
        new = buy(authed_client).json()["session_id"]
        assert rows(SESSION) == [session_row(user, new)]

    def test_an_unreachable_expire_creates_anyway_and_keeps_the_row(
        self, authed_client, user
    ):
        old = buy(authed_client).json()["session_id"]
        STATE.expire_answers[old] = "unreachable"
        resp = buy(authed_client)
        assert resp.status_code == 200
        new = resp.json()["session_id"]
        assert len(STATE.creates) == 2
        assert sorted(rows(SESSION)) == sorted([session_row(user, old), session_row(user, new)])

        STATE.expire_answers[old] = "expired"
        third = buy(authed_client).json()["session_id"]
        assert [s for s, _ in STATE.expires] == [old, old, new]
        assert rows(SESSION) == [session_row(user, third)]

    def test_a_refused_expire_is_paid_and_nothing_is_created(self, authed_client, user):
        old = buy(authed_client).json()["session_id"]
        STATE.expire_answers[old] = "paid"
        resp = buy(authed_client)
        assert_refused(resp, reason="checkout_in_progress", resolution="retry",
                       status=None)
        assert int(resp["Retry-After"]) >= 1
        assert len(STATE.creates) == 1
        assert rows(SESSION) == [session_row(user, old)]
        assert rows(LEASE) == []

    @pytest.mark.parametrize("keep_row", [True, False])
    def test_the_webhook_grants_a_paid_session_with_or_without_its_row(
        self, authed_client, api_client, user, keep_row
    ):
        old = buy(authed_client).json()["session_id"]
        if not keep_row:
            ProviderGrant.objects.filter(scope=SESSION).delete()
        event = {
            "id": sid("evt", f"paid-{keep_row}"),
            "type": "checkout.session.completed",
            "created": int(timezone.now().timestamp()),
            "data": {"object": {
                "id": old, "mode": "subscription", "payment_status": "paid",
                "currency": "usd", "customer": CUS, "subscription": SUB,
                "client_reference_id": str(user.pk),
                "metadata": {"user_id": str(user.pk), "plan": "pro"},
            }},
        }
        resp = api_client.post(WEBHOOK_URL, data=json.dumps(event),
                               content_type="application/json",
                               HTTP_STRIPE_SIGNATURE="good")
        assert resp.status_code == 200, resp.content
        sub = Subscription.objects.get(user=user)
        assert (sub.plan, sub.status, sub.stripe_subscription_id) == ("pro", "active", SUB)
        assert Transaction.objects.filter(wallet__user=user).count() == 1
        assert rows(SESSION) == []

    def test_a_package_completion_leaves_plan_session_rows_alone(
        self, authed_client, api_client, user
    ):
        old = buy(authed_client).json()["session_id"]
        event = {
            "id": sid("evt", "package-done"),
            "type": "checkout.session.completed",
            "created": int(timezone.now().timestamp()),
            "data": {"object": {
                "id": sid("cs", "package"), "mode": "payment", "payment_status": "paid",
                "currency": "usd", "amount_total": 500,
                "client_reference_id": str(user.pk),
                "metadata": {"user_id": str(user.pk), "package": "starter"},
            }},
        }
        api_client.post(WEBHOOK_URL, data=json.dumps(event),
                        content_type="application/json", HTTP_STRIPE_SIGNATURE="good")
        assert rows(SESSION) == [session_row(user, old)]

    def test_rows_older_than_the_session_lifetime_are_left_to_the_sweep(
        self, authed_client, user
    ):
        old = buy(authed_client).json()["session_id"]
        ProviderGrant.objects.filter(scope=SESSION).update(
            created_at=timezone.now() - timedelta(seconds=24 * 3600 + GRACE - 30))
        inside = buy(authed_client).json()["session_id"]
        assert [s for s, _ in STATE.expires] == [old]
        ProviderGrant.objects.filter(scope=SESSION).update(
            created_at=timezone.now() - timedelta(seconds=24 * 3600 + GRACE + 1))
        new = buy(authed_client).json()["session_id"]
        assert [s for s, _ in STATE.expires] == [old]
        assert sorted(rows(SESSION)) == sorted(
            [session_row(user, inside), session_row(user, new)])

    def test_the_lifetime_follows_the_setting(self, authed_client, user, settings):
        settings.STAPEL_BILLING = {
            **settings.STAPEL_BILLING, "CHECKOUT_SESSION_TTL_SECONDS": 1800,
        }
        billing_settings.reload()
        buy(authed_client)
        assert STATE.creates[0]["options"]["expires_in_seconds"] == 1800
        ProviderGrant.objects.filter(scope=SESSION).update(
            created_at=timezone.now() - timedelta(seconds=1800 + GRACE + 1))
        buy(authed_client)
        assert STATE.expires == []

    @pytest.mark.parametrize("configured, sent", [(60, 1800), (100000, 86400), (None, None)])
    def test_the_lifetime_is_held_to_the_providers_bounds(
        self, authed_client, user, settings, configured, sent
    ):
        settings.STAPEL_BILLING = {
            **settings.STAPEL_BILLING, "CHECKOUT_SESSION_TTL_SECONDS": configured,
        }
        billing_settings.reload()
        buy(authed_client)
        assert STATE.creates[0]["options"]["expires_in_seconds"] == sent

    def test_a_session_id_too_long_for_the_row_is_skipped_with_an_error(
        self, authed_client, user, caplog, monkeypatch
    ):
        monkeypatch.setattr(STATE, "next_session", lambda: "cs_" + "x" * 300)
        with caplog.at_level(logging.ERROR, logger="stapel_billing.services"):
            resp = buy(authed_client)
        assert resp.status_code == 200
        assert rows(SESSION) == []
        assert any("too long" in r.getMessage() for r in caplog.records)


# ─── Phase 3 refuses: the new session is expired, no URL ────


@pytest.mark.django_db
class TestPhaseThreeRefuses:
    def test_a_lease_collected_meanwhile(self, authed_client, user):
        STATE.on_create = lambda: ProviderGrant.objects.filter(scope=LEASE).delete()
        resp = buy(authed_client)
        assert_refused(resp, reason="checkout_in_progress", resolution="retry",
                       status=None)
        assert "checkout_url" not in resp.json()
        (new,) = STATE.session_ids
        assert [s for s, _ in STATE.expires] == [new]
        assert rows(SESSION) == []

    def test_a_row_that_became_renewing_meanwhile(self, authed_client, user):
        Subscription.objects.create(user=user)

        def webhook_lands():
            Subscription.objects.filter(user=user).update(
                plan="pro", status="active", stripe_subscription_id=SUB,
                stripe_customer_id=CUS, current_period_end=timezone.now() + timedelta(days=30))

        STATE.on_create = webhook_lands
        resp = buy(authed_client)
        assert resp.status_code == 409
        assert resp.json()["params"]["reason"] == "checkout_in_progress"
        (new,) = STATE.session_ids
        assert [s for s, _ in STATE.expires] == [new]
        assert rows(SESSION) == [] and rows(LEASE) == []

    def test_busy_in_phase_three(self, authed_client, user, monkeypatch):
        from stapel_billing.payments import PaymentBusy

        def busy(*args, **kwargs):
            raise PaymentBusy("lost a lock wait twice")

        monkeypatch.setattr(services, "_plan_checkout_record_session", busy)
        resp = buy(authed_client)
        assert resp.status_code == 409
        assert resp.json()["params"]["reason"] == "checkout_in_progress"
        (new,) = STATE.session_ids
        assert [s for s, _ in STATE.expires] == [new]
        assert rows(SESSION) == [] and rows(LEASE) == []

    def test_busy_in_phase_one_writes_nothing_and_asks_nobody(
        self, authed_client, user, monkeypatch
    ):
        from stapel_billing.payments import PaymentBusy

        def busy(*args, **kwargs):
            raise PaymentBusy("lost a lock wait twice")

        monkeypatch.setattr(services, "_plan_checkout_take_lease", busy)
        resp = buy(authed_client)
        assert resp.status_code == 409
        assert resp.json()["params"]["reason"] == "checkout_in_progress"
        assert STATE.creates == [] and ProviderGrant.objects.count() == 0


# ─── The provider seam ──────────────────────────────────────


@pytest.mark.django_db
class TestProviderOptions:
    def test_a_provider_without_the_attribute_gets_the_five_keywords(
        self, authed_client, user, strict_provider
    ):
        first = buy(authed_client)
        assert first.status_code == 200
        second = buy(authed_client)
        assert second.status_code == 200
        assert [c["options"] for c in STATE.creates] == [{}, {}]
        # Not expired, so the older one stays on record until its lifetime ends.
        assert rows(SESSION) == [
            session_row(user, first.json()["session_id"]),
            session_row(user, second.json()["session_id"]),
        ]

    def test_the_base_expire_is_not_implemented(self):
        with pytest.raises(NotImplementedError):
            StrictProvider().expire_checkout_session("cs_whatever")
        assert PaymentProvider.checkout_session_options is False


# ─── No provider call inside a transaction ──────────────────


@pytest.fixture
def atomic_requests(monkeypatch):
    monkeypatch.setitem(connections["default"].settings_dict, "ATOMIC_REQUESTS", True)


@pytest.mark.django_db(transaction=True)
def test_under_atomic_requests_the_provider_is_asked_outside_a_transaction(
    atomic_requests, authed_client, user
):
    buy(authed_client)
    resp = buy(authed_client)
    assert resp.status_code == 200
    assert [c["in_transaction"] for c in STATE.creates] == [False, False]
    assert [in_txn for _, in_txn in STATE.expires] == [False]


def test_the_checkout_view_opts_out_of_atomic_requests():
    from django.urls import resolve

    func = resolve(CHECKOUT_URL).func
    assert getattr(func, "_non_atomic_requests", set()) >= {"default"}


@pytest.mark.django_db(transaction=True)
def test_inside_a_callers_transaction_it_works_with_one_warning(user, caplog):
    with caplog.at_level(logging.WARNING, logger="stapel_billing.services"):
        with transaction.atomic():
            url, session = services.create_checkout_session(
                user=user, package=None, plan="pro",
                success_url="https://app.example/ok", cancel_url="https://app.example/no",
            )
    assert url.endswith(session)
    warnings = [r for r in caplog.records if "inside a database transaction" in r.getMessage()]
    assert len(warnings) == 1
    assert rows(SESSION) == [session_row(user, session)]


@pytest.mark.django_db
def test_no_warning_under_the_test_cases_own_block(user, caplog):
    with caplog.at_level(logging.WARNING, logger="stapel_billing.services"):
        services.create_checkout_session(
            user=user, package=None, plan="pro",
            success_url="https://app.example/ok", cancel_url="https://app.example/no",
        )
    assert not [r for r in caplog.records if "inside a database transaction" in r.getMessage()]


@pytest.mark.django_db
def test_without_a_provider_the_answer_is_still_501_first(authed_client, user, settings):
    row(user)
    settings.STAPEL_BILLING = {**settings.STAPEL_BILLING, "PAYMENT_PROVIDER": None}
    billing_settings.reload()
    resp = buy(authed_client)
    assert resp.status_code == 501
    assert ProviderGrant.objects.count() == 0


# ─── Housekeeping and erasure ───────────────────────────────


@pytest.mark.django_db
class TestHousekeeping:
    @pytest.fixture
    def expired_sessions(self, monkeypatch):
        """The provider reads every session as expired."""
        monkeypatch.setattr(
            PaymentProvider, "checkout_session_state", lambda self, session_id: "expired")

    def test_abandoned_rows_and_stale_leases_are_dropped(self, user, expired_sessions):
        now = timezone.now()
        old_session = ProviderGrant.objects.create(
            provider=LOCAL, scope=SESSION, external_id=f"{user.pk}:{sid('cs', 'old')}")
        young_session = ProviderGrant.objects.create(
            provider=LOCAL, scope=SESSION, external_id=f"{user.pk}:{sid('cs', 'young')}")
        stale_lease = ProviderGrant.objects.create(
            provider=LOCAL, scope=LEASE, external_id=str(user.pk))
        fresh_lease = ProviderGrant.objects.create(
            provider=LOCAL, scope=LEASE, external_id="another-user")
        ProviderGrant.objects.filter(pk=old_session.pk).update(
            created_at=now - timedelta(seconds=24 * 3600 + GRACE + 1))
        ProviderGrant.objects.filter(pk=stale_lease.pk).update(
            created_at=now - timedelta(seconds=LEASE_SECONDS + 1))

        assert services._drop_abandoned_plan_checkout_rows() == 2

        left = set(ProviderGrant.objects.values_list("pk", flat=True))
        assert left == {young_session.pk, fresh_lease.pk}
        assert services._drop_abandoned_plan_checkout_rows() == 0

    def test_the_hourly_task_drops_abandoned_rows_and_keeps_live_ones(
        self, user, caplog, expired_sessions
    ):
        from stapel_billing.tasks import settle_plan_checkouts

        now = timezone.now()
        abandoned_session = ProviderGrant.objects.create(
            provider=LOCAL, scope=SESSION, external_id=f"{user.pk}:{sid('cs', 'abandoned')}")
        abandoned_lease = ProviderGrant.objects.create(
            provider=LOCAL, scope=LEASE, external_id=str(user.pk))
        live_session = ProviderGrant.objects.create(
            provider=LOCAL, scope=SESSION, external_id=f"{user.pk}:{sid('cs', 'live')}")
        live_lease = ProviderGrant.objects.create(
            provider=LOCAL, scope=LEASE, external_id="another-user")
        ProviderGrant.objects.filter(pk=abandoned_session.pk).update(
            created_at=now - timedelta(seconds=24 * 3600 + GRACE + 1))
        ProviderGrant.objects.filter(pk=abandoned_lease.pk).update(
            created_at=now - timedelta(hours=1))

        with caplog.at_level(logging.INFO, logger="stapel_billing.tasks"):
            assert settle_plan_checkouts() == {"plan_checkout_rows_dropped": 2}

        assert set(ProviderGrant.objects.values_list("pk", flat=True)) == {
            live_session.pk, live_lease.pk}
        assert [r.getMessage() for r in caplog.records if r.name == "stapel_billing.tasks"] == [
            "settle_plan_checkouts: dropped 2 abandoned plan checkout row(s)"]

    def test_a_host_that_sells_no_plans_runs_the_task_with_three_queries(
        self, settings, django_assert_num_queries
    ):
        from stapel_billing.tasks import settle_plan_checkouts

        settings.STAPEL_BILLING = {
            **settings.STAPEL_BILLING, "PLANS": [], "PAYMENT_PROVIDER": None}
        billing_settings.reload()
        with django_assert_num_queries(3):
            assert settle_plan_checkouts() == {}

    def test_erasure_deletes_the_users_lease_and_session_rows_only(self, user,
                                                                     django_user_model):
        from stapel_billing.gdpr import erase_subject

        other = django_user_model.objects.create_user(username="other", password="x")
        for who in (user, other):
            ProviderGrant.objects.create(provider=LOCAL, scope=LEASE, external_id=str(who.pk))
            ProviderGrant.objects.create(
                provider=LOCAL, scope=SESSION, external_id=f"{who.pk}:{sid('cs', str(who.pk))}")
        kept = ProviderGrant.objects.create(
            provider="stripe", scope="checkout_session", external_id=sid("cs", "claimed"))

        counts = erase_subject("account", user.pk)

        assert set(counts) == {"wallets", "subscriptions", "transactions", "credit_holds",
                               "credit_debts", "webhook_events", "payments",
                               "cancellation_surveys"}
        assert rows(LEASE) == [str(other.pk)]
        assert rows(SESSION) == [f"{other.pk}:{sid('cs', str(other.pk))}"]
        assert ProviderGrant.objects.filter(pk=kept.pk).exists()
        assert not ProviderGrant.objects.filter(external_id__contains=str(user.pk) + ":").exists()


# ─── System check ───────────────────────────────────────────


class TestPortalCheck:
    def _run(self):
        from stapel_billing.checks import check_plan_exits

        return [m.id for m in check_plan_exits(None)]

    def test_plans_sold_without_any_portal_return_url_warns(self, settings):
        settings.STAPEL_BILLING = {**settings.STAPEL_BILLING, "PORTAL_RETURN_URL": ""}
        settings.FRONTEND_URL = ""
        billing_settings.reload()
        assert self._run() == ["stapel_billing.W115"]

    def test_a_frontend_url_is_enough(self, settings):
        settings.STAPEL_BILLING = {**settings.STAPEL_BILLING, "PORTAL_RETURN_URL": ""}
        settings.FRONTEND_URL = "https://app.example"
        billing_settings.reload()
        assert self._run() == []

    def test_a_portal_return_url_is_enough(self, settings):
        settings.STAPEL_BILLING = {
            **settings.STAPEL_BILLING, "PORTAL_RETURN_URL": "https://app.example/billing"}
        settings.FRONTEND_URL = ""
        billing_settings.reload()
        assert self._run() == []

    def test_a_host_that_sells_no_credits_is_not_warned(self, settings):
        settings.STAPEL_BILLING = {
            **settings.STAPEL_BILLING, "PORTAL_RETURN_URL": "", "PAYMENT_PROVIDER": None}
        settings.FRONTEND_URL = ""
        billing_settings.reload()
        assert self._run() == []


# ─── The Stripe adapter (a fake SDK; the real answers are unverified) ───


class _StripeError(Exception):
    def __init__(self, message, http_status=None):
        super().__init__(message)
        self.http_status = http_status


class _FakeSessions:
    def __init__(self):
        self.created = []
        self.expire_error = None
        self.retrieve_error = None
        self.status = "open"
        self.calls = []

    def create(self, **kwargs):
        self.created.append(kwargs)
        return {"url": "https://stripe.test/checkout", "id": "cs_test_1"}

    def expire(self, session_id):
        self.calls.append(("expire", session_id))
        if self.expire_error is not None:
            raise self.expire_error
        return {"id": session_id, "status": "expired"}

    def retrieve(self, session_id):
        self.calls.append(("retrieve", session_id))
        if self.retrieve_error is not None:
            raise self.retrieve_error
        return {"id": session_id, "status": self.status}


@pytest.fixture
def stripe_sessions(monkeypatch, settings):
    import sys
    import types

    sessions = _FakeSessions()
    fake = types.ModuleType("stripe")
    fake.api_key = None
    fake.checkout = types.SimpleNamespace(Session=sessions)
    monkeypatch.setitem(sys.modules, "stripe", fake)
    settings.STRIPE_SECRET_KEY = "sk_test_fake"
    return sessions


@pytest.mark.django_db
class TestStripeAdapter:
    def _stripe(self):
        from stapel_billing.providers.stripe import StripeProvider

        return StripeProvider()

    def test_it_declares_the_options(self):
        assert self._stripe().checkout_session_options is True

    def test_expired(self, stripe_sessions):
        assert self._stripe().expire_checkout_session("cs_1") == "expired"

    @pytest.mark.parametrize("status, answer", [
        ("expired", "already_expired"), ("complete", "paid"), ("open", "paid"),
    ])
    def test_a_refusal_is_measured(self, stripe_sessions, status, answer):
        stripe_sessions.expire_error = _StripeError("only open sessions", 400)
        stripe_sessions.status = status
        assert self._stripe().expire_checkout_session("cs_1") == answer
        assert stripe_sessions.calls == [("expire", "cs_1"), ("retrieve", "cs_1")]

    def test_a_refusal_that_cannot_be_read_is_paid(self, stripe_sessions):
        stripe_sessions.expire_error = _StripeError("only open sessions", 400)
        stripe_sessions.retrieve_error = _StripeError("timed out", None)
        assert self._stripe().expire_checkout_session("cs_1") == "paid"

    def test_no_such_session_is_missing(self, stripe_sessions):
        gone = _StripeError("no such session", 404)
        gone.code = "resource_missing"
        stripe_sessions.expire_error = stripe_sessions.retrieve_error = gone
        assert self._stripe().expire_checkout_session("cs_1") == "missing"

    def test_a_404_without_the_code_is_no_answer(self, stripe_sessions):
        stripe_sessions.expire_error = _StripeError("unknown url", 404)
        stripe_sessions.retrieve_error = _StripeError("unknown url", 404)
        with pytest.raises(ProviderUnavailable):
            self._stripe().expire_checkout_session("cs_1")

    @pytest.mark.parametrize("http_status", [None, 401, 409, 429, 500, 503])
    def test_no_answer_is_unavailable_not_paid(self, stripe_sessions, http_status):
        stripe_sessions.expire_error = _StripeError("network", http_status)
        with pytest.raises(ProviderUnavailable):
            self._stripe().expire_checkout_session("cs_1")
        assert stripe_sessions.calls == [("expire", "cs_1")]

    def test_a_plan_session_carries_the_key_and_the_expiry(self, stripe_sessions, user):
        import time

        before = int(time.time())
        self._stripe().create_checkout_session(
            user=user, package=None, plan="pro", success_url="https://s",
            cancel_url="https://c", idempotence_key="plan-checkout:k:h",
            expires_in_seconds=1800,
        )
        sent = stripe_sessions.created[0]
        assert sent["idempotency_key"] == "plan-checkout:k:h"
        assert before + 1800 < sent["expires_at"] <= int(time.time()) + 1800 + 120

    def test_without_options_nothing_extra_is_sent(self, stripe_sessions, user):
        self._stripe().create_checkout_session(
            user=user, package=None, plan="pro", success_url="https://s",
            cancel_url="https://c",
        )
        assert "idempotency_key" not in stripe_sessions.created[0]
        assert "expires_at" not in stripe_sessions.created[0]
