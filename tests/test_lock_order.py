"""Lock order of the credit and plan lane: forbidden edges.

The rule is in MODULE.md ("Lock order"); the recorder that enforces it over
the whole suite is tests/lock_order.py. This file holds three kinds of test:

* the recorder's own controls, on PostgreSQL only: each forbidden edge,
  taken on purpose against a real server, is reported; an allowed edge is
  not; the recorder is armed and has counted transactions;
* the classifier, on any database (pure string checks);
* the three call sites the rule changed, on any database. On PostgreSQL the
  recorder watches them as it watches every test.
"""
import json
import os
from datetime import timedelta

import pytest
from django.db import connection, transaction
from django.utils import timezone

from stapel_billing import services
from stapel_billing.models import (
    CreditLot,
    LotSource,
    ProviderGrant,
    StripeWebhookEvent,
    Subscription,
    Transaction,
    TransactionType,
    Wallet,
)

from stapel_billing.tests.lock_order import classify, forbidden, recorder
from stapel_billing.tests.stripe_ids import sid
from stapel_billing.tests.test_webhooks import PROVIDER_PATH, _checkout_event, _post

needs_postgres = pytest.mark.skipif(
    not os.environ.get("STAPEL_TEST_DATABASE_URL"),
    reason="needs a real Postgres: set STAPEL_TEST_DATABASE_URL",
)


# ─── The recorder's controls (PostgreSQL) ───


@needs_postgres
@pytest.mark.django_db
class TestTheRecorderSeesForbiddenEdges:
    def test_it_is_armed(self):
        assert connection.vendor == "postgresql"
        assert recorder.armed

    def test_wallet_then_subscription(self, user):
        assert connection.vendor == "postgresql"
        with recorder.expecting() as found:
            with transaction.atomic():
                services._lock_wallet(user)
                Subscription.objects.create(user=user)
        assert [(v.after, v.label) for v in found] == [("wallet", "subscription")]

    def test_lot_then_wallet(self, user):
        assert connection.vendor == "postgresql"
        services.credit(
            user=user, credits=10, type=TransactionType.CREDIT_PURCHASE,
            source=LotSource.PURCHASE,
        )
        with recorder.expecting() as found:
            with transaction.atomic():
                CreditLot.objects.filter(wallet__user=user).update(
                    expires_at=timezone.now() + timedelta(days=1)
                )
                Wallet.objects.select_for_update().get(user=user)
        assert [(v.after, v.label) for v in found] == [("lot", "wallet")]

    @pytest.mark.parametrize(
        "scope", [ProviderGrant.SCOPE_INVOICE, ProviderGrant.SCOPE_CHECKOUT_SESSION]
    )
    def test_a_subscription_claim_then_the_subscription(self, user, scope):
        assert connection.vendor == "postgresql"
        with recorder.expecting() as found:
            with transaction.atomic():
                services.claim_provider_object(scope=scope, external_id="obj-1")
                Subscription.objects.update_or_create(user=user, defaults={})
        assert [(v.after, v.label) for v in found] == [
            (f"grant:{scope}", "subscription")
        ]

    def test_anything_then_the_webhook_event(self, user):
        assert connection.vendor == "postgresql"
        with recorder.expecting() as found:
            with transaction.atomic():
                Subscription.objects.create(user=user)
                StripeWebhookEvent.objects.create(
                    stripe_event_id="evt-late", event_type="t", payload={}
                )
        assert [(v.after, v.label) for v in found] == [
            ("subscription", "webhook_event")
        ]

    def test_wallet_then_a_refund_fact_claim_is_allowed(self, user):
        """The refund-fact and plan-bundle paths take wallet -> grant."""
        assert connection.vendor == "postgresql"
        with recorder.expecting() as found:
            with transaction.atomic():
                services._lock_wallet(user)
                services.claim_provider_object(
                    scope=ProviderGrant.SCOPE_REFUND_FACT, external_id="ch-1:100"
                )
        assert found == []

    def test_each_transaction_is_its_own(self, user):
        """Two transactions in one test do not chain into one order."""
        assert connection.vendor == "postgresql"
        with recorder.expecting() as found:
            with transaction.atomic():
                services._lock_wallet(user)
            with transaction.atomic():
                Subscription.objects.create(user=user)
        assert found == []


# ─── The classifier (any database) ───


class TestClassify:
    def test_a_locking_select_names_its_table(self):
        sql = (
            'SELECT "billing_subscription"."id" FROM "billing_subscription" '
            'WHERE "billing_subscription"."user_id" IN (%s) FOR NO KEY UPDATE'
        )
        assert classify(sql, (1,)) == ["subscription"]

    def test_a_plain_select_locks_nothing(self):
        assert classify('SELECT "id" FROM "billing_wallet" WHERE "id" = %s', (1,)) == []

    def test_a_subquery_table_is_not_locked_by_an_update(self):
        sql = (
            'UPDATE "billing_credit_lot" SET "expires_at" = %s WHERE "id" IN '
            '(SELECT U0."id" FROM "billing_credit_lot" U0 INNER JOIN '
            '"billing_wallet" U1 ON (U0."wallet_id" = U1."id"))'
        )
        assert classify(sql, (None,)) == ["lot"]

    def test_a_join_under_for_update_locks_both_tables(self):
        sql = (
            'SELECT "billing_credit_lot"."id" FROM "billing_credit_lot" INNER JOIN '
            '"billing_wallet" ON ("billing_credit_lot"."wallet_id" = '
            '"billing_wallet"."id") WHERE "billing_wallet"."user_id" = %s FOR UPDATE'
        )
        assert classify(sql, (1,)) == ["lot", "wallet"]

    def test_a_grant_insert_is_labelled_with_its_scope(self):
        sql = (
            'INSERT INTO "billing_provider_grant" ("id", "provider", "scope", '
            '"external_id", "created_at") VALUES (%s, %s, %s, %s, %s)'
        )
        assert classify(sql, ("u", "stripe", "invoice", "in_1", None)) == [
            "grant:invoice"
        ]

    def test_a_grant_of_unreadable_scope_is_forbidden_before_a_subscription(self):
        sql = 'DELETE FROM "billing_provider_grant" WHERE "id" = %s'
        assert classify(sql, ("u",)) == ["grant:?"]

    def test_a_bulk_insert_names_every_scope_of_its_columns(self):
        sql = (
            'INSERT INTO "billing_provider_grant" ("id", "scope") '
            'SELECT * FROM UNNEST((%s)::uuid[], (%s)::varchar[]) ON CONFLICT DO NOTHING'
        )
        assert classify(sql, (["a", "b"], ["erased_user", "erased_object"])) == [
            "grant:erased_object", "grant:erased_user"]
        assert classify(sql, (["a", "b"], ["invoice", "new"])) == ["grant:?", "grant:invoice"]
        assert forbidden("grant:?", "subscription")

    def test_the_allowed_edges_are_allowed(self):
        for after in ("grant:refund_fact", "grant:plan_bundle", "grant:clawback"):
            assert forbidden("wallet", after) is None
        assert forbidden("subscription", "wallet") is None
        assert forbidden("wallet", "lot") is None


# ─── The call sites the rule changed (any database) ───


@pytest.fixture
def json_provider(settings):
    from stapel_billing.conf import billing_settings

    settings.STAPEL_BILLING = {"PAYMENT_PROVIDER": PROVIDER_PATH}
    yield
    billing_settings.reload()


@pytest.mark.django_db
class TestCheckoutLocksTheSubscriptionFirst:
    def test_a_first_plan_purchase_creates_the_row_and_grants(
        self, api_client, user, json_provider
    ):
        assert not Subscription.objects.filter(user=user).exists()

        resp = _post(api_client, _checkout_event(user, event_id=sid("evt", "lo1"), plan="pro"))

        assert resp.status_code == 200
        sub = Subscription.objects.get(user=user)
        assert (sub.plan, sub.stripe_subscription_id) == ("pro", sid("sub", "1"))
        assert Wallet.objects.get(user=user).balance == 300

    def test_a_session_naming_a_package_and_a_plan_grants_the_package_only(
        self, api_client, user, json_provider
    ):
        event = _checkout_event(
            user, event_id=sid("evt", "lo2"), package="starter", plan="pro"
        )

        resp = _post(api_client, event)

        assert resp.status_code == 200
        assert Wallet.objects.get(user=user).balance == 500
        assert not Subscription.objects.filter(user=user).exists()

    def test_a_lost_claim_leaves_no_row_behind(self, user, json_provider):
        event = _checkout_event(user, event_id=sid("evt", "lo3"), plan="pro")
        session_id = event["data"]["object"]["id"]
        ProviderGrant.objects.create(
            scope=ProviderGrant.SCOPE_CHECKOUT_SESSION, external_id=session_id
        )

        services.handle_checkout_completed(json.loads(json.dumps(event)))

        assert not Subscription.objects.filter(user=user).exists()
        assert not Transaction.objects.exists()

    def test_a_plan_branch_that_ends_without_writing_leaves_no_row(
        self, user, json_provider, monkeypatch
    ):
        """Any exit of the plan branch before its write removes a row the
        handler created to lock, not only a lost claim."""
        real = services._reconcile_checkout_session
        calls = []

        def second_call_refuses(obj, **kwargs):
            calls.append(kwargs["expected_mode"])
            if len(calls) == 1:
                return real(obj, **kwargs)
            return "refused by the test"

        monkeypatch.setattr(
            services, "_reconcile_checkout_session", second_call_refuses
        )
        event = _checkout_event(user, event_id=sid("evt", "lo5"), plan="pro")

        services.handle_checkout_completed(json.loads(json.dumps(event)))

        assert calls == ["subscription", "subscription"]
        assert not Subscription.objects.filter(user=user).exists()
        assert not Transaction.objects.exists()

    def test_a_redelivery_keeps_the_existing_row(
        self, api_client, user, json_provider
    ):
        event = _checkout_event(user, event_id=sid("evt", "lo4"), plan="pro")
        _post(api_client, event)
        first = Subscription.objects.get(user=user)

        services.handle_checkout_completed(json.loads(json.dumps(event)))

        again = Subscription.objects.get(user=user)
        assert again.pk == first.pk
        assert again.updated_at == first.updated_at
        assert Wallet.objects.get(user=user).balance == 300


@pytest.mark.django_db
class TestStampingLocksAnExistingWalletOnly:
    def test_a_user_without_a_wallet_gets_none(self, user):
        sub = Subscription.objects.create(
            user=user,
            plan="pro",
            stripe_subscription_id=sid("sub", "nowallet"),
            current_period_end=timezone.now() + timedelta(days=30),
        )

        assert services._stamp_subscription_period(sub) == 0
        assert not Wallet.objects.filter(user=user).exists()

    def test_an_undated_bundle_is_stamped(self, user):
        end = timezone.now() + timedelta(days=30)
        sub = Subscription.objects.create(
            user=user, plan="pro", stripe_subscription_id=sid("sub", "stamp"),
            current_period_end=end,
        )
        services.credit(
            user=user, credits=300, type=TransactionType.SUBSCRIPTION_BONUS,
            source=LotSource.SUBSCRIPTION, expires_at=None,
            metadata={"stripe_subscription_id": sid("sub", "stamp")},
        )

        assert services._stamp_subscription_period(sub) == 1
        assert CreditLot.objects.get(wallet__user=user).expires_at == end

    def test_a_detached_subscription_locks_no_wallet(self, user):
        """A merge detaches a row (user NULL) and the provider keeps sending
        its events. No wallet is locked, and the lots v0.29.0 dated for such
        a row (undated, live, granted by this subscription, in a wallet with
        no owner) are still dated."""
        from django.contrib.auth import get_user_model
        from django.test.utils import CaptureQueriesContext

        other = get_user_model().objects.create_user(
            username="other", email="other@example.com", password="x-1234567890"
        )
        end = timezone.now() + timedelta(days=30)
        services.credit(
            user=user, credits=300, type=TransactionType.SUBSCRIPTION_BONUS,
            source=LotSource.SUBSCRIPTION, expires_at=None,
            metadata={"stripe_subscription_id": sid("sub", "detached")},
        )
        services.credit(
            user=other, credits=50, type=TransactionType.CREDIT_PURCHASE,
            source=LotSource.PURCHASE,
        )
        Wallet.objects.filter(user__in=[user, other]).update(user=None)
        sub = Subscription.objects.create(
            user=None, plan="pro", stripe_subscription_id=sid("sub", "detached"),
            current_period_end=end,
        )

        with CaptureQueriesContext(connection) as queries:
            stamped = services._stamp_subscription_period(sub)

        assert not [
            q["sql"] for q in queries.captured_queries
            if "billing_wallet" in q["sql"] and "FOR " in q["sql"]
            and not q["sql"].lstrip().upper().startswith("UPDATE")
        ]
        assert stamped == 1
        assert CreditLot.objects.get(source=LotSource.SUBSCRIPTION).expires_at == end
        assert CreditLot.objects.get(source=LotSource.PURCHASE).expires_at is None
