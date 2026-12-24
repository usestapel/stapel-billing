# ruff: noqa: F811
"""An erasure reaches every subscription of the account, and nothing comes back."""
import json
import logging
import random
import threading
import time
import types
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.db import connection, transaction

from stapel_billing import services
from stapel_billing.models import (
    PendingSubscriptionPeriod,
    ProviderGrant,
    StripeWebhookEvent,
    Subscription,
    Transaction,
    TransactionType,
    Wallet,
)
from stapel_billing.tests.test_account_closure import (
    CUS,
    STATE,
    SUB,
    T0,
    BareProvider,
    ClosingProvider,
    NoFetchProvider,
    _close,
    _open_session,
    _path,
    _pending,
    _reopen,
    _request_erasure,
    _rows_naming,
    _webhook,
    configure,  # noqa: F401
    subscription,  # noqa: F401
)

TWO_DAYS = timedelta(days=2)


def _live(ref, **fields):
    STATE.subscriptions[ref] = {
        "id": ref, "status": "active", "cancel_at_period_end": False, **fields}


def _ended(ref):
    return STATE.subscriptions[ref]["status"] == "canceled"


def _age(row, by=TWO_DAYS):
    ProviderGrant.objects.filter(pk=row.pk).update(created_at=row.created_at - by)


def _ledger(user, **metadata):
    wallet, _ = Wallet.objects.get_or_create(user=user)
    return Transaction.objects.create(
        wallet=wallet, type=TransactionType.SUBSCRIPTION_BONUS, credits_delta=0,
        balance_after=0, metadata=metadata)


def _duplicate(ref):
    return ProviderGrant.objects.create(
        provider="local", scope="duplicate_subscription", external_id=ref)


@pytest.fixture
def other(django_user_model):
    return django_user_model.objects.create(username="other", email="other@example.com")


@pytest.mark.django_db
class TestSessionsPastTheirLifetime:
    @pytest.mark.parametrize("kind", ["plan", "package"])
    def test_a_paid_one_holds_the_erasure(self, user, configure, kind):
        _age(_open_session(user, "cs_paid", kind))
        STATE.sessions["cs_paid"] = "complete"
        with pytest.raises(_pending(), match="send it again"):
            _request_erasure(user)
        assert _request_erasure.receipts == []

    def test_an_expired_one_does_not(self, user, configure):
        _age(_open_session(user))
        STATE.sessions["cs_open"] = "expired"
        assert len(_request_erasure(user)) == 1

    def test_a_paid_one_whose_payment_is_applied_does_not(self, user, configure):
        _open_session(user, "cs_paid")
        STATE.sessions["cs_paid"] = "complete"
        ProviderGrant.objects.create(scope="checkout_session", external_id="cs_paid")
        assert len(_request_erasure(user)) == 1
        assert _rows_naming("cs_paid") == []

    @pytest.mark.parametrize("state, kept", [
        ("expired", False), ("complete", True), ("open", True), ("missing", True)])
    def test_the_hourly_sweep_keeps_what_is_not_known_to_be_over(
        self, user, configure, state, kept, caplog
    ):
        _age(_open_session(user))
        STATE.sessions = {"cs_open": state} if state != "missing" else {}
        assert services._drop_abandoned_plan_checkout_rows() == (0 if kept else 1)
        assert bool(_rows_naming("cs_open")) is kept
        assert ("send their checkout.session.completed" in caplog.text) is (
            state == "complete")
        assert "cs_open" not in caplog.text

    def test_the_sweep_drops_an_applied_one(self, user, configure):
        _age(_open_session(user))
        STATE.sessions["cs_open"] = "complete"
        ProviderGrant.objects.create(scope="checkout_session", external_id="cs_open")
        assert services._drop_abandoned_plan_checkout_rows() == 1

    def test_the_sweep_keeps_the_row_when_the_provider_does_not_answer(
        self, user, configure
    ):
        _age(_open_session(user), timedelta(days=90))
        STATE.faults["state"] = ["fail"]
        assert services._drop_abandoned_plan_checkout_rows() == 0

    def test_an_adapter_that_cannot_read_keeps_the_row_for_a_month(self, user, configure):
        configure(PAYMENT_PROVIDER=_path(BareProvider))
        _age(_open_session(user, "cs_new"))
        _age(_open_session(user, "cs_old"), timedelta(days=31))
        assert services._drop_abandoned_plan_checkout_rows() == 1
        assert _rows_naming("cs_new") and not _rows_naming("cs_old")


@pytest.mark.django_db
class TestSubscriptionsNoRowNames:
    @pytest.mark.parametrize("parked", ["event", "event and period"])
    def test_one_a_stored_event_names_is_ended(self, client, user, configure, parked):
        _live("sub_new")
        assert _webhook(client, "customer.subscription.created", {
            "object": "subscription", "id": "sub_new", "customer": "cus_new",
            "status": "active", "metadata": {"user_id": str(user.id)},
            "current_period_end": int(time.time()) + 86400,
        }).json() == {"status": "ok"}
        assert PendingSubscriptionPeriod.objects.count() == 1
        if parked == "event":
            PendingSubscriptionPeriod.objects.all().delete()
        assert len(_request_erasure(user)) == 1
        assert _ended("sub_new")
        assert _rows_naming("sub_new", "cus_new", str(user.id)) == []

    def test_one_that_cannot_be_ended_holds_and_can_be_released(self, client, user, configure):
        from django.core.management import call_command

        StripeWebhookEvent.objects.create(
            stripe_event_id="evt_1", event_type="invoice.paid", payload={"data": {"object": {
                "object": "invoice", "id": "in_1", "customer": "cus_new",
                "subscription": "sub_new",
                "subscription_details": {"metadata": {"user_id": str(user.id)}}}}})
        with pytest.raises(_pending()) as held:
            _request_erasure(user)
        row = str(held.value).split()[1].rstrip(":")
        assert ProviderGrant.objects.get(pk=row).scope == "account_subscription"
        call_command("billing_release_erasure", row, actor="7", reason="purged test data")
        assert len(_request_erasure(user)) == 1

    @pytest.mark.parametrize("key", ["stripe_subscription_id", "duplicate_of"])
    def test_one_only_the_ledger_names_is_ended(self, user, subscription, key):
        _live("sub_other")
        _ledger(user, **{key: "sub_other"})
        assert len(_request_erasure(user)) == 1
        assert _ended(SUB) and _ended("sub_other")

    def test_one_another_user_s_row_names_is_left_alone(self, user, other, subscription):
        _live("sub_other")
        Subscription.objects.create(user=other, stripe_subscription_id="sub_other")
        _ledger(user, stripe_subscription_id="sub_other")
        assert len(_request_erasure(user)) == 1
        assert not _ended("sub_other")
        assert Subscription.objects.get(user=other).stripe_subscription_id == "sub_other"

    def test_one_failure_does_not_keep_the_others_charging(self, user, subscription):
        _live("sub_other")
        _ledger(user, stripe_subscription_id="sub_other")
        STATE.faults["cancel_now"] = ["fail"]
        with pytest.raises(_pending()):
            _request_erasure(user)
        assert _ended("sub_other") and not _ended(SUB)
        assert _request_erasure.receipts == []
        assert len(_request_erasure(user)) == 1

    def test_one_recorded_meanwhile_holds_the_erasure(self, user, subscription):
        from stapel_billing import account_closure

        real = account_closure.stop_charges_for_erasure

        def then_a_payment(key):
            done = real(key)
            _ledger(user, stripe_subscription_id="sub_late")
            return done

        with patch.object(account_closure, "stop_charges_for_erasure", then_a_payment):
            with pytest.raises(_pending(), match="meanwhile"):
                _request_erasure(user)


@pytest.mark.django_db
class TestDuplicates:
    def test_a_recorded_one_is_linked_to_its_user_and_ended(self, user, subscription):
        _live("sub_loser")
        with patch.object(services, "emit"):
            assert services._record_duplicate(
                user=user, loser="sub_loser", kept=SUB, kept_plan="pro",
                loser_plan="pro", rule="newer")
        assert len(_request_erasure(user)) == 1
        assert _ended("sub_loser")
        assert _rows_naming("sub_loser") == []

    @pytest.mark.parametrize("fields", [
        {"metadata": {"user_id": "{user}"}}, {"customer": CUS}])
    def test_one_the_provider_says_is_theirs_is_ended(self, user, subscription, fields):
        _live("sub_loser", **json.loads(json.dumps(fields).replace("{user}", str(user.id))))
        _duplicate("sub_loser")
        assert len(_request_erasure(user)) == 1
        assert _ended("sub_loser")

    def test_one_that_names_nobody_stops_renewing(self, user, subscription):
        _live("sub_loser")
        _duplicate("sub_loser")
        assert len(_request_erasure(user)) == 1
        assert STATE.subscriptions["sub_loser"]["cancel_at_period_end"] is True
        assert not _ended("sub_loser")

    @pytest.mark.parametrize("op", ["fetch", "cancel_at_period_end"])
    def test_one_that_could_not_be_settled_holds(self, user, configure, op):
        _live("sub_loser")
        _duplicate("sub_loser")
        STATE.faults[op] = ["fail"]
        with pytest.raises(_pending()):
            _request_erasure(user)
        assert len(_request_erasure(user)) == 1

    @pytest.mark.parametrize("known_by", ["metadata", "customer", "ledger"])
    def test_another_user_s_is_left_alone(self, user, other, subscription, known_by):
        _live("sub_loser", **{
            "metadata": {"metadata": {"user_id": str(other.id)}},
            "customer": {"customer": "cus_other"}, "ledger": {}}[known_by])
        Subscription.objects.create(user=other, stripe_customer_id="cus_other")
        if known_by == "ledger":
            _ledger(other, stripe_subscription_id="sub_loser")
        _duplicate("sub_loser")
        assert len(_request_erasure(user)) == 1
        assert STATE.subscriptions["sub_loser"]["cancel_at_period_end"] is False
        assert not _ended("sub_loser")


@pytest.mark.django_db
class TestRowsWithoutTheirUser:
    @pytest.mark.parametrize("held_first", [True, False])
    def test_the_user_row_is_deleted_before_the_erasure(
        self, user, subscription, held_first
    ):
        _ledger(user, stripe_invoice_id="in_1")
        gone = types.SimpleNamespace(id=user.id)
        if held_first:
            STATE.faults["cancel_now"] = ["fail"]
            with pytest.raises(_pending()):
                _request_erasure(user)
        user.delete()
        STATE.faults["cancel_now"] = ["fail"]
        with pytest.raises(_pending()):
            _request_erasure(gone)
        assert not _ended(SUB)
        assert len(_request_erasure(gone)) == 1
        assert _ended(SUB)
        assert _rows_naming(SUB, CUS, "in_1", str(gone.id)) == []
        assert Wallet.objects.get().user_pseudonym.startswith("erased:")

    def test_the_operator_can_release_such_a_row(self, user, subscription):
        from django.core.management import call_command

        STATE.subscriptions.clear()
        STATE.customers.clear()
        gone = types.SimpleNamespace(id=user.id)
        with pytest.raises(_pending()):
            _request_erasure(user)
        user.delete()
        call_command("billing_release_erasure", str(subscription.pk), actor="7",
                     reason="purged test data")
        assert len(_request_erasure(gone)) == 1

    def _merge(self, user, other):
        _live("sub_b")
        STATE.customers.add("cus_b")
        Subscription.objects.create(
            user=other, plan="pro", stripe_subscription_id="sub_b", stripe_customer_id="cus_b")
        services.merge_wallets(from_user_id=user.id, into_user_id=other.id)

    def test_the_detached_row_of_a_merged_account_goes_with_the_survivor(
        self, user, other, subscription
    ):
        self._merge(user, other)
        assert Subscription.objects.get(pk=subscription.pk).user_id is None
        assert len(_request_erasure(other)) == 1
        assert _ended(SUB) and _ended("sub_b")
        assert _rows_naming(SUB, CUS, "sub_b", str(user.id), str(other.id)) == []

    def test_a_merge_of_a_merge_too(self, user, other, subscription, django_user_model):
        self._merge(user, other)
        last = django_user_model.objects.create(username="last", email="last@example.com")
        Subscription.objects.create(user=last)
        services.merge_wallets(from_user_id=other.id, into_user_id=last.id)
        assert len(_request_erasure(last)) == 1
        assert _ended(SUB) and _ended("sub_b")

    def test_the_open_sessions_of_a_merged_account_are_expired(self, user, other, configure):
        _open_session(user)
        services.merge_wallets(from_user_id=user.id, into_user_id=other.id)
        assert len(_request_erasure(other)) == 1
        assert STATE.sessions == {"cs_open": "expired"}

    def test_a_row_detached_by_an_older_release_is_found_through_the_ledger(
        self, user, other, subscription
    ):
        Subscription.objects.filter(pk=subscription.pk).update(user=None)
        _ledger(other, stripe_subscription_id=SUB)
        assert len(_request_erasure(other)) == 1
        assert _ended(SUB) and _rows_naming(SUB, CUS) == []

    def test_one_without_any_link_is_in_the_audit(self, other, user, subscription):
        from stapel_billing.account_closure import LOOKS_LIVE, audit_closed_accounts

        Subscription.objects.filter(pk=subscription.pk).update(user=None)
        assert len(_request_erasure(other)) == 1
        assert audit_closed_accounts()[LOOKS_LIVE] == [subscription.pk]


@pytest.mark.django_db
def test_a_malformed_key_is_not_redelivered(configure):
    assert _request_erasure(types.SimpleNamespace(id="not-a-key")) == []


@pytest.mark.django_db
def test_the_key_may_be_spelled_in_upper_case(user, subscription):
    _open_session(user)
    assert len(_request_erasure(types.SimpleNamespace(id=str(user.id).upper()))) == 1
    assert STATE.sessions == {"cs_open": "expired"}
    assert _rows_naming("cs_open", SUB, str(user.id)) == []


class _Crash(BaseException):
    pass


@pytest.mark.django_db
class TestAClosureThatCrashed:
    """The provider turned the renewal off; the transaction did not commit."""

    def _crash(self, user, canceled_at):
        with pytest.raises(_Crash), transaction.atomic():
            _close(user)
            raise _Crash
        assert STATE.subscriptions[SUB]["cancel_at_period_end"] is True
        assert not ProviderGrant.objects.filter(scope="closure_renewal_off").exists()
        if canceled_at is not None:
            STATE.subscriptions[SUB]["canceled_at"] = int(canceled_at.timestamp())

    @pytest.mark.parametrize("webhook_first", [False, True])
    def test_the_retry_knows_it_by_its_time_and_the_plan_is_resumed(
        self, user, subscription, webhook_first
    ):
        self._crash(user, T0 + timedelta(seconds=5))
        if webhook_first:
            Subscription.objects.update(cancel_at_period_end=True)
        _close(user)
        subscription.refresh_from_db()
        assert subscription.cancel_at_period_end is True
        _reopen(user)
        assert STATE.ops("resume") == [SUB]
        assert STATE.subscriptions[SUB]["cancel_at_period_end"] is False

    def test_a_retry_after_the_reopening_resumes_it(self, user, subscription):
        self._crash(user, T0 + timedelta(seconds=5))
        _reopen(user)
        assert STATE.ops("resume") == []
        _close(user)
        assert STATE.ops("resume") == [SUB]

    @pytest.mark.parametrize("reopened_first", [False, True])
    def test_without_a_time_a_person_is_told(self, user, subscription, reopened_first, caplog):
        self._crash(user, None)
        for step in (_reopen, _close) if reopened_first else (_close, _reopen):
            step(user)
        assert STATE.ops("resume") == []
        told = [r for r in caplog.records if r.levelno == logging.ERROR]
        assert len(told) == 1 and str(subscription.pk) in told[0].getMessage()
        assert SUB not in caplog.text

    @pytest.mark.parametrize("before, told", [(3600, False), (30, True)])
    def test_the_customer_s_own_cancel_is_not_undone(
        self, user, subscription, caplog, before, told
    ):
        _live(SUB, cancel_at_period_end=True,
              canceled_at=int((T0 - timedelta(seconds=before)).timestamp()))
        _close(user)
        _reopen(user)
        assert STATE.effects == []
        assert ("is not known" in caplog.text) is told

    def test_a_cancel_after_the_reopening_is_not_undone(self, user, subscription, caplog):
        _close(user)
        _reopen(user)
        STATE.subscriptions[SUB].update(
            cancel_at_period_end=True, canceled_at=int((T0 + TWO_DAYS).timestamp()))
        _close(user)
        assert STATE.ops("resume") == [SUB]
        assert "is not known" not in caplog.text

    def test_a_provider_that_cannot_reread(self, user, subscription, configure):
        """The provider's own event told the row about our cancel."""
        configure(PAYMENT_PROVIDER=_path(NoFetchProvider))
        self._crash(user, None)
        Subscription.objects.update(
            cancel_at_period_end=True, cancelled_at=T0 + timedelta(seconds=5))
        _close(user)
        _reopen(user)
        assert STATE.subscriptions[SUB]["cancel_at_period_end"] is False


@pytest.mark.django_db
def test_the_records_of_a_closure_leave_with_a_period_end_erasure(
    user, subscription, configure
):
    configure(ERASURE_SUBSCRIPTION_CANCEL="period_end")
    _close(user)
    assert ProviderGrant.objects.filter(scope="closure_renewal_off").exists()
    assert len(_request_erasure(user)) == 1
    assert _rows_naming(SUB, CUS, str(user.id)) == []


@pytest.mark.django_db
class TestNoProviderIdInTheLog:
    class Refusal(Exception):
        def __init__(self, op):
            super().__init__(f"{op} of {SUB} {CUS} cs_open")

    @pytest.mark.parametrize("op", ["fetch", "cancel_now", "expire", "customer"])
    def test_an_erasure_that_waits(self, user, subscription, op, caplog):
        caplog.set_level(logging.DEBUG)
        _open_session(user)
        if op == "customer":
            STATE.subscriptions.clear()
        STATE.faults[op], STATE.error = [op and "fail"], self.Refusal
        with pytest.raises(_pending()) as held:
            _request_erasure(user)
        assert not any(ref in caplog.text + str(held.value) for ref in (SUB, CUS, "cs_open"))
        assert "Refusal" in caplog.text or op == "fetch"

    @pytest.mark.parametrize("op", ["cancel_at_period_end", "resume"])
    def test_a_closure_that_waits(self, user, subscription, op, caplog):
        caplog.set_level(logging.DEBUG)
        STATE.faults[op], STATE.error = ["fail"], self.Refusal
        with pytest.raises(_pending()):
            _close(user)
            _reopen(user)
        assert SUB not in caplog.text and CUS not in caplog.text

    @pytest.mark.parametrize("answers", [
        [(500, "x")], [(400, "cs_open is no"), (404, "cs_open url")],
        [(400, "cs_open is no"), (500, "cs_open")], [(400, "cs_open is no"), None]])
    def test_a_session_through_the_stripe_adapter(
        self, user, configure, monkeypatch, caplog, answers
    ):
        import stripe

        from stapel_billing.providers.stripe import StripeProvider

        class Client(stripe.HTTPClient):
            name = "answers"

            def request_with_retries(self, *args, **kwargs):
                answer = answers.pop(0)
                if answer is None:
                    body = {"id": "cs_open", "object": "checkout.session", "status": "complete"}
                    return json.dumps(body), 200, {}
                return json.dumps({"error": {"message": answer[1]}}), answer[0], {}

        monkeypatch.setattr(stripe, "default_http_client", Client())
        monkeypatch.setattr(StripeProvider, "api_key", property(lambda self: "sk_test_wire"))
        _open_session(user)
        configure(PAYMENT_PROVIDER=_path(StripeProvider),
                  STRIPE_LOOKUP_USES_SDK_HTTP_CLIENT=True)
        STATE.sessions["cs_open"] = "open"
        caplog.set_level(logging.WARNING)
        with pytest.raises(_pending()):
            _request_erasure(user)
        assert "cs_open" not in caplog.text


@pytest.mark.django_db
@pytest.mark.parametrize("kind", [
    "checkout.session.async_payment_succeeded", "charge.succeeded", "payment_intent.succeeded"])
def test_a_payment_after_the_erasure_is_an_error_line(client, user, subscription, caplog, kind):
    _request_erasure(user)
    caplog.clear()
    obj = {"object": "x", "id": "x_1", "customer": CUS}
    assert _webhook(client, kind, obj).json() == {"status": "dropped"}
    assert [r for r in caplog.records if r.levelno == logging.ERROR]


@pytest.mark.skipif("connection.vendor != 'postgresql'")
@pytest.mark.django_db(transaction=True)
class TestAWebhookBesideTheErasure:
    def _invoice(self, n):
        return {"object": "invoice", "id": f"in_r{n}", "customer": f"cus_r{n}",
                "subscription": f"sub_r{n}", "status": "paid", "currency": "usd",
                "billing_reason": "subscription_cycle", "amount_paid": 1000}

    def _account(self, model, n, wallet=True):
        _live(f"sub_r{n}")
        STATE.customers.add(f"cus_r{n}")
        user = model.objects.create(username=f"r{n}", email=f"r{n}@example.com")
        Subscription.objects.create(
            user=user, plan="pro", stripe_subscription_id=f"sub_r{n}",
            stripe_customer_id=f"cus_r{n}")
        if wallet:
            Wallet.objects.get_or_create(user=user)
        return user

    def _both(self, *steps):
        errors = []

        def run(step):
            try:
                step()
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                connection.close()

        threads = [threading.Thread(target=run, args=(step,)) for step in steps]
        [t.start() for t in threads]
        [t.join(30) for t in threads]
        assert not any(t.is_alive() for t in threads)
        return errors

    def _erase(self, user):
        from stapel_billing.gdpr import erase_subject

        with transaction.atomic():
            erase_subject("account", str(user.id))

    def test_two_deliveries_of_one_request_are_both_done(self, django_user_model, configure):
        user = self._account(django_user_model, 0)
        barrier, real = threading.Barrier(2), ClosingProvider.fetch_subscription

        def together(provider, ref):
            answer = real(provider, ref)
            barrier.wait(10)
            return answer

        with patch.object(ClosingProvider, "fetch_subscription", together):
            assert self._both(lambda: self._erase(user), lambda: self._erase(user)) == []
        assert self._left(user) == []

    def _left(self, *users):
        named = _rows_naming("sub_r", "cus_r", "in_r", *(str(u.id) for u in users))
        return named + [w.pk for w in Wallet.objects.filter(user__in=users)]

    @pytest.mark.parametrize("wallet", [True, False])
    def test_sixty_pairs_leave_nothing(self, django_user_model, configure, wallet):
        from django.test import Client

        rng, users = random.Random(7), []
        for n in range(60):
            user = self._account(django_user_model, n, wallet)
            users.append(user)
            delay = rng.uniform(-0.02, 0.02)

            def hook():
                time.sleep(max(delay, 0))
                _webhook(Client(), "invoice.paid", self._invoice(n), event_id=f"evt_r{n}")

            def erase():
                time.sleep(max(-delay, 0))
                self._erase(user)

            assert self._both(hook, erase) == []
        assert self._left(*users) == []

    @pytest.mark.parametrize("wallet", [True, False])
    def test_an_erasure_waits_for_the_handler_that_runs(
        self, django_user_model, configure, wallet
    ):
        from django.test import Client

        user = self._account(django_user_model, 0, wallet)
        inside, real = threading.Event(), services.claim_provider_object

        def slow(**kwargs):
            if kwargs["scope"] == "invoice":
                inside.set()
                time.sleep(0.6)
            return real(**kwargs)

        def erase():
            inside.wait(10)
            self._erase(user)

        with patch.object(services, "claim_provider_object", slow):
            errors = self._both(
                lambda: _webhook(Client(), "invoice.paid", self._invoice(0)), erase)
        assert errors == [] and inside.is_set()
        assert self._left(user) == []

    def test_a_handler_waits_for_the_erasure_that_runs(self, django_user_model, configure):
        from django.test import Client

        from stapel_billing import erased_subjects

        user = self._account(django_user_model, 0)
        inside, real = threading.Event(), erased_subjects.remember_erased
        answers = []

        def slow(*args):
            real(*args)
            inside.set()
            time.sleep(0.6)

        def hook():
            inside.wait(10)
            answers.append(
                _webhook(Client(), "invoice.paid", self._invoice(0)).json()["status"])

        with patch.object(erased_subjects, "remember_erased", slow):
            errors = self._both(lambda: self._erase(user), hook)
        assert errors == [] and answers == ["dropped"]
        assert self._left(user) == []
