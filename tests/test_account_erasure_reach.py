# ruff: noqa: F811
"""An erasure reaches every subscription of the account, and nothing comes back."""
import contextlib
import json
import logging
import random
import threading
import time
import types
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.db import connection, connections, transaction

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


def _cancelled_by_the_customer(at):
    STATE.subscriptions[SUB].update(
        cancel_at_period_end=True, canceled_at=int(at.timestamp()) if at else None)


def _asks_a_person(caplog, sub):
    told = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    assert SUB not in caplog.text
    return len(told) == 1 and str(sub.pk) in told[0] and "is not known" in told[0]


def _second(n):
    return T0 + timedelta(seconds=n)


@pytest.mark.django_db(transaction=True)
class TestTheCustomersOwnCancelIsNeverUndone:
    """Whatever the clocks say: the closure sent no cancel."""

    @pytest.mark.parametrize("cancelled, closed", [
        (-600, 0), (-30, 0), (None, 0),
        (300, 0),  # the closure event is handled late
        (-30, -40),  # our clock is 40 seconds behind
    ])
    def test_before_the_closure_was_handled(
        self, user, subscription, caplog, cancelled, closed
    ):
        _cancelled_by_the_customer(None if cancelled is None else _second(cancelled))
        _close(user, _second(closed))
        _reopen(user)
        assert STATE.effects == []
        # Without a second connection a lost record cannot be ruled out.
        assert _asks_a_person(caplog, subscription) is (connection.vendor == "sqlite")

    @pytest.mark.parametrize("crashed", [False, True])
    @pytest.mark.parametrize("cancelled", [300, 3595, 3605])
    def test_the_closure_is_handled_after_the_reopening(
        self, user, subscription, cancelled, crashed
    ):
        if crashed:
            _crash(_close, user)
            _reopen(user)
            if connection.vendor == "sqlite":
                STATE.subscriptions[SUB]["cancel_at_period_end"] = False
        else:
            _reopen(user)
        _cancelled_by_the_customer(_second(cancelled))
        before = list(STATE.effects)
        _close(user)
        assert STATE.effects == before
        assert STATE.subscriptions[SUB]["cancel_at_period_end"] is True

    def test_after_a_resume_that_was_rolled_back(self, user, subscription):
        _close(user)
        _crash(_reopen, user)
        if connection.vendor == "sqlite":
            pytest.skip("the record is rolled back with the caller")
        _cancelled_by_the_customer(_second(3700))
        _reopen(user)
        assert STATE.ops("resume") == [SUB]

    def test_a_failed_attempt_of_ours_does_not_claim_it(self, user, subscription, caplog):
        STATE.faults["cancel_at_period_end"] = ["fail"]
        with pytest.raises(_pending()):
            _close(user)
        _cancelled_by_the_customer(_second(300))
        _close(user)
        _reopen(user)
        assert STATE.effects == []
        assert "is not known" in caplog.text

    @pytest.mark.parametrize("failed_first", [False, True])
    def test_an_adapter_that_cannot_reread(
        self, user, subscription, configure, caplog, failed_first
    ):
        configure(PAYMENT_PROVIDER=_path(NoFetchProvider))
        if failed_first:
            STATE.faults["cancel_at_period_end"] = ["fail"]
            with pytest.raises(_pending()):
                _close(user)
            caplog.clear()
        _cancelled_by_the_customer(_second(300))
        Subscription.objects.update(cancel_at_period_end=True, cancelled_at=_second(300))
        _close(user)
        _reopen(user)
        assert STATE.effects == []
        assert _asks_a_person(caplog, subscription) is (
            failed_first or connection.vendor == "sqlite")


@contextlib.contextmanager
def _before_the_cancel_lands(step):
    real, steps = ClosingProvider.cancel_subscription, [step]

    def cancel(provider, ref):
        if steps:
            steps.pop()()
        return real(provider, ref)

    with patch.object(ClosingProvider, "cancel_subscription", cancel):
        yield


def _closure_rows(user):
    return list(ProviderGrant.objects.filter(
        scope__startswith="closure_renewal").values_list("scope", "external_id"))


def _elsewhere(step):
    """Run *step* on another connection, to its end."""
    errors = []

    def run():
        try:
            step()
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            connection.close()

    thread = threading.Thread(target=run)
    thread.start()
    thread.join(30)
    assert not thread.is_alive() and errors == []


@pytest.mark.django_db(transaction=True)
class TestARecordBelongsToOneClosure:
    LATER = T0 + timedelta(days=60)

    def _left_behind(self, scope, cancelled=True):
        ProviderGrant.objects.create(
            provider="local", scope=scope,
            external_id=f"{SUB}:{int(T0.timestamp() * 1000)}")
        if cancelled:
            ProviderGrant.objects.create(
                provider="local", scope="closure_cancelled",
                external_id=f"{Subscription.objects.get().user_id}:"
                            f"{int(_second(3600).timestamp() * 1000)}")

    @pytest.mark.parametrize("scope", ["closure_renewal_off", "closure_renewal_intent"])
    @pytest.mark.parametrize("steps", ["close, reopen", "reopen", "reopen, close"])
    @pytest.mark.parametrize("cancelled", [True, False])
    def test_it_resumes_nothing_after_a_later_one(
        self, user, subscription, caplog, scope, steps, cancelled
    ):
        if not cancelled and not steps.startswith("close"):
            pytest.skip("that is the first closure's own cancellation")
        self._left_behind(scope, cancelled)
        _cancelled_by_the_customer(self.LATER - timedelta(days=1))
        for step in steps.split(", "):
            if step == "close":
                _close(user, self.LATER)
            else:
                _reopen(user, self.LATER + timedelta(hours=1))
        assert STATE.effects == []
        assert _asks_a_person(caplog, subscription)
        assert _closure_rows(user) == []
        subscription.refresh_from_db()
        assert subscription.cancel_at_period_end is False  # the webhook's to say

    def test_an_answer_confirms_its_own_only(self, user, subscription):
        def another_closure():
            ProviderGrant.objects.filter(scope="closure_renewal_intent").update(
                external_id=f"{SUB}:5")

        with _before_the_cancel_lands(another_closure):
            _close(user)
        assert _closure_rows(user) == [("closure_renewal_intent", f"{SUB}:5")]

    def test_a_later_closure_has_its_own(self, user, subscription):
        self._left_behind("closure_renewal_off")
        _close(user, self.LATER)
        started = int(self.LATER.timestamp() * 1000)
        assert _closure_rows(user) == [("closure_renewal_off", f"{SUB}:{started}")]
        _reopen(user, self.LATER + timedelta(hours=1))
        assert STATE.ops("resume") == [SUB] and _closure_rows(user) == []

    @pytest.mark.parametrize("next_steps", ["close, reopen", "reopen, close"])
    def test_a_cancellation_stamped_before_its_closure_goes_to_a_person(
        self, user, subscription, caplog, next_steps
    ):
        _close(user, _second(1))
        _reopen(user, _second(0.9))
        assert STATE.ops("resume") == [] and _closure_rows(user) == []
        assert _asks_a_person(caplog, subscription)

        _cancelled_by_the_customer(self.LATER - timedelta(days=1))
        for step in next_steps.split(", "):
            if step == "close":
                _close(user, self.LATER)
            else:
                _reopen(user, self.LATER + timedelta(seconds=1))
        assert STATE.ops("resume") == [] and _closure_rows(user) == []

    def test_one_that_finds_the_renewal_on_says_nothing(
        self, user, subscription, caplog
    ):
        _close(user, _second(1))
        STATE.subscriptions[SUB]["cancel_at_period_end"] = False
        _reopen(user, _second(0.9))
        assert STATE.ops("resume") == [] and "is not known" not in caplog.text

    def test_an_old_closure_event_leaves_the_later_closure_alone(
        self, user, subscription, caplog
    ):
        _close(user)
        _reopen(user, _second(60))
        _close(user, self.LATER)
        _close(user)
        assert "is not known" not in caplog.text and len(_closure_rows(user)) == 1
        _reopen(user, self.LATER + timedelta(hours=1))
        assert STATE.ops("resume") == [SUB, SUB]


@pytest.mark.skipif("connection.vendor != 'postgresql'")
@pytest.mark.django_db(transaction=True)
class TestAClosureBesideAnotherWorker:
    @pytest.fixture(autouse=True)
    def salt(self, db):
        """Made by the first digest; two first ones wait for each other."""
        from stapel_billing.erased_subjects import account_digest

        account_digest("anyone")

    @pytest.mark.parametrize("landed", [False, True])
    def test_its_cancellation_in_a_batch_still_open(
        self, user, subscription, caplog, landed
    ):
        handled, done = threading.Event(), threading.Event()

        def batch():
            try:
                with transaction.atomic():
                    _reopen(user)
                    handled.set()
                    done.wait(20)
            finally:
                handled.set()
                connection.close()

        worker = threading.Thread(target=batch)

        def reopened():
            STATE.on_cancel = None
            worker.start()
            assert handled.wait(20)

        if landed:
            STATE.on_cancel = reopened
        with contextlib.nullcontext() if landed else _before_the_cancel_lands(reopened):
            with transaction.atomic():
                _close(user)
        done.set()
        worker.join(20)
        assert STATE.subscriptions[SUB]["cancel_at_period_end"] is landed
        assert STATE.ops("resume") == ([] if landed else [SUB])
        if landed:
            assert _asks_a_person(caplog, subscription)
        else:
            assert not [r for r in caplog.records if r.levelno == logging.ERROR]
        assert _closure_rows(user) == []

        STATE.calls.clear()
        _cancelled_by_the_customer(T0 + timedelta(days=59))
        for step, day in ((_close, 60), (_reopen, 61)):
            with transaction.atomic():
                step(user, T0 + timedelta(days=day))
        assert STATE.ops("resume") == []

    def test_a_transaction_without_the_private_mark_of_a_test_case(
        self, user, subscription
    ):
        seen, outer = [], transaction.atomic()
        del outer._from_testcase
        with outer:
            _close(user)
            _elsewhere(lambda: seen.extend(_closure_rows(user)))
        assert [scope for scope, _ in seen] == ["closure_renewal_off"]

    def test_the_moment_is_committed_before_the_record_is_looked_for(
        self, user, subscription
    ):
        from stapel_billing import account_closure

        seen, real = [], account_closure._undo

        def undo(*args, **kwargs):
            _elsewhere(lambda: seen.append(
                ProviderGrant.objects.filter(scope="closure_cancelled").exists()))
            return real(*args, **kwargs)

        with patch.object(account_closure, "_undo", undo), transaction.atomic():
            _reopen(user)
        assert seen == [True]

    @pytest.mark.parametrize("timing", ["immediate", "period_end"])
    @pytest.mark.parametrize("closure", ["immediate", "period_end"])
    def test_an_erasure_between_the_cancel_and_its_confirmation(
        self, user, subscription, configure, timing, closure
    ):
        from stapel_billing.gdpr import erase_subject

        configure(ERASURE_SUBSCRIPTION_CANCEL=timing, CLOSURE_SUBSCRIPTION_CANCEL=closure)
        erased = []

        def erasure():
            STATE.on_cancel = None
            _elsewhere(lambda: erased.append(erase_subject("account", str(user.id))))
            erased.append(Subscription.objects.values().get(pk=subscription.pk))

        op = "cancel_subscription" if closure == "period_end" else "cancel_subscription_now"
        real, steps = getattr(ClosingProvider, op), [erasure]

        def answered_late(provider, ref):
            result = real(provider, ref)
            if steps:
                steps.pop()()
            return result

        with patch.object(ClosingProvider, op, answered_late):
            with transaction.atomic():
                _close(user)
        assert erased[0]["subscriptions"] == 1
        for _ in range(2):
            assert _rows_naming(SUB, CUS, str(user.id)) == []
            assert not ProviderGrant.objects.filter(scope__startswith="closure_").exists()
            assert Subscription.objects.values().get(pk=subscription.pk) == erased[1]
            _close(user)

    @pytest.mark.parametrize("step", ["close", "close, found off", "reopen"])
    def test_no_row_is_written_beside_an_erasure(self, user, subscription, step):
        """It has deleted the account's rows and not committed yet."""
        from stapel_billing import account_closure, erased_subjects
        from stapel_billing.gdpr import erase_subject

        deleted, real = threading.Event(), erased_subjects.forget_claims
        guard = account_closure._hold_off_an_erasure

        def slow(*args):
            real(*args)
            deleted.set()
            time.sleep(0.6)

        def erasure():
            try:
                with transaction.atomic():
                    erase_subject("account", str(user.id))
            finally:
                deleted.set()
                connection.close()

        worker = threading.Thread(target=erasure)

        def beside(*args):
            worker.start()
            assert deleted.wait(20)
            return guard(*args)

        if step == "close, found off":
            _cancelled_by_the_customer(T0)
            ProviderGrant.objects.create(
                provider="local", scope="closure_renewal_off", external_id=f"{SUB}:1")
        with patch.object(erased_subjects, "forget_claims", slow):
            with patch.object(account_closure, "_hold_off_an_erasure", beside):
                with pytest.raises(_pending()), transaction.atomic():
                    (_reopen if step == "reopen" else _close)(user)
        worker.join(20)
        assert STATE.ops("cancel_at_period_end") == []
        assert _rows_naming(SUB, CUS, str(user.id)) == []


class _Crash(BaseException):
    pass


def _crash(step, *args):
    """*step* runs in the relay's transaction, whose process then dies."""
    with pytest.raises(_Crash), transaction.atomic():
        step(*args)
        raise _Crash


@pytest.mark.django_db(transaction=True)
class TestAClosureThatCrashed:
    """The provider turned the renewal off; the transaction did not commit."""

    @pytest.mark.parametrize("canceled_at", [None, 5, 3601])
    @pytest.mark.parametrize("reopened_first", [False, True])
    def test_a_confirmed_cancel_is_undone(
        self, user, subscription, reopened_first, canceled_at, caplog
    ):
        _crash(_close, user)
        if canceled_at:
            STATE.subscriptions[SUB]["canceled_at"] = int(_second(canceled_at).timestamp())
        for step in (_reopen, _close) if reopened_first else (_close, _reopen):
            step(user)
        subscription.refresh_from_db()
        if connection.vendor == "sqlite":
            assert STATE.ops("resume") == [] and _asks_a_person(caplog, subscription)
            return
        assert STATE.ops("resume") == [SUB]
        assert STATE.subscriptions[SUB]["cancel_at_period_end"] is False
        assert subscription.cancel_at_period_end is False
        assert not ProviderGrant.objects.filter(scope__startswith="closure_renewal").exists()

    def test_the_retry_writes_the_row(self, user, subscription):
        _crash(_close, user)
        _close(user)
        subscription.refresh_from_db()
        assert STATE.ops("cancel_at_period_end") == [SUB]
        assert subscription.cancel_at_period_end is (connection.vendor != "sqlite")

    @pytest.mark.parametrize("canceled_at", [None, 5, 3601])
    @pytest.mark.parametrize("reopened_first", [False, True])
    def test_an_unconfirmed_cancel_goes_to_a_person(
        self, user, subscription, reopened_first, canceled_at, caplog
    ):
        """The answer never came, whatever the provider's time says."""
        def died():
            raise _Crash

        STATE.on_cancel = died
        with pytest.raises(_Crash), transaction.atomic():
            _close(user)
        STATE.on_cancel = None
        _cancelled_by_the_customer(_second(canceled_at) if canceled_at else None)
        for step in (_reopen, _close) if reopened_first else (_close, _reopen):
            step(user)
        assert STATE.ops("resume") == []
        assert _asks_a_person(caplog, subscription)

    def test_a_lost_answer_goes_to_a_person(self, user, subscription, caplog):
        STATE.faults["cancel_at_period_end"] = ["timeout"]
        with pytest.raises(_pending()):
            _close(user)
        caplog.clear()
        _close(user)
        _reopen(user)
        assert STATE.ops("resume") == []
        assert _asks_a_person(caplog, subscription)

    def test_a_cancel_that_failed_and_then_worked_is_undone(self, user, subscription):
        STATE.faults["cancel_at_period_end"] = ["fail"]
        with pytest.raises(_pending()):
            _close(user)
        _close(user)
        _reopen(user)
        assert STATE.subscriptions[SUB]["cancel_at_period_end"] is False

    @pytest.mark.skipif("connection.vendor == 'sqlite'")
    def test_the_intent_is_committed_before_the_provider_is_asked(self, user, subscription):
        seen = []

        def look():
            def other():
                seen.extend(ProviderGrant.objects.filter(
                    scope__startswith="closure_").values_list("scope", flat=True))
                connection.close()

            thread = threading.Thread(target=other)
            thread.start()
            thread.join(10)

        STATE.on_cancel = look
        with transaction.atomic():
            _close(user)
        assert seen == ["closure_renewal_intent"]

    def test_a_cancel_that_never_arrived_leaves_nothing(self, user, subscription, caplog):
        STATE.faults["cancel_at_period_end"] = ["fail"]
        with pytest.raises(_pending()):
            _close(user)
        _reopen(user)
        assert "is not known" not in caplog.text
        _close(user)
        assert STATE.effects == []
        assert not ProviderGrant.objects.filter(scope__startswith="closure_renewal").exists()

    def test_a_late_delivery_finishes_the_resume(self, user, subscription):
        """Reopened while the provider was being asked, and the resume failed."""
        STATE.faults["resume"] = ["fail"]
        with _before_the_cancel_lands(lambda: _reopen(user)), pytest.raises(_pending()):
            _close(user)
        assert STATE.subscriptions[SUB]["cancel_at_period_end"] is True
        _close(user)
        assert STATE.subscriptions[SUB]["cancel_at_period_end"] is False

    @pytest.mark.skipif("connection.vendor == 'sqlite'")
    def test_the_second_connection_is_closed(self, user, subscription):
        used, closed = set(), []
        wrapper = type(connections["default"])
        connect, close = wrapper.connect, wrapper.close

        def connecting(self):
            used.add(id(self))
            return connect(self)

        def closing(self):
            closed.append(id(self))
            return close(self)

        with patch.object(wrapper, "connect", connecting):
            with patch.object(wrapper, "close", closing), transaction.atomic():
                _close(user)
        assert used and used <= set(closed)

    def test_no_intent_no_call(self, user, subscription):
        from django.db import DatabaseError

        real = ProviderGrant.objects.create

        def create(**fields):
            if fields["scope"] == "closure_renewal_intent":
                raise DatabaseError
            return real(**fields)

        with patch.object(ProviderGrant.objects, "create", create):
            with pytest.raises(_pending()):
                _close(user)
        assert STATE.effects == []

    def test_a_closure_and_its_cancellation_in_one_batch(self, user, subscription):
        with transaction.atomic():
            for day in (0, 2):
                _close(user, T0 + timedelta(days=day))
                _reopen(user, T0 + timedelta(days=day + 1))
        assert STATE.ops("resume") == [SUB, SUB]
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

    @pytest.fixture
    def server(self, monkeypatch, configure):
        """The real SDK over HTTP to a local server that refuses to cancel."""
        import http.server

        import stripe

        from stapel_billing.providers.stripe import StripeProvider

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                ref = self.path.split("?")[0].rsplit("/", 1)[1]
                self._answer(200, {
                    "id": ref, "object": "subscription", "status": "active",
                    "cancel_at_period_end": False,
                    "items": {"object": "list", "data": []}})

            def do_POST(self):
                self.rfile.read(int(self.headers.get("content-length") or 0))
                self._answer(500, {"error": {"message": f"no {self.path}"}})

            do_DELETE = do_POST

            def _answer(self, status, body):
                httpd.paths.append(self.path)
                if httpd.drops:
                    self.close_connection = True
                    self.connection.close()
                    return
                raw = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("content-length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *args):
                pass

        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        httpd.paths, httpd.drops = [], False
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        monkeypatch.setattr(stripe, "api_base", f"http://127.0.0.1:{httpd.server_port}")
        monkeypatch.setattr(StripeProvider, "api_key", property(lambda self: "sk_test_wire"))
        monkeypatch.setattr(StripeProvider, "_lookup_session_cache", None)
        configure(PAYMENT_PROVIDER=_path(StripeProvider))
        yield httpd
        httpd.shutdown()
        httpd.server_close()

    @pytest.fixture
    def every_line(self):
        """What any logger emits, from DEBUG, whatever its own level."""
        lines = []

        class Handler(logging.Handler):
            def emit(self, record):
                lines.append(f"{record.name}: {record.getMessage()}")

        handler, before = Handler(), []
        for logger in [logging.getLogger(), *map(logging.getLogger, list(
                logging.root.manager.loggerDict))]:
            before.append((logger, logger.level, logger.disabled))
            logger.setLevel(logging.DEBUG)
            logger.disabled = False
            if logger is logging.root or not logger.propagate:
                logger.addHandler(handler)
        yield lines
        for logger, level, disabled in before:
            logger.removeHandler(handler)
            logger.setLevel(level)
            logger.disabled = disabled

    @pytest.mark.parametrize("step", ["erase", "close"])
    def test_nothing_of_the_sdk_at_any_level(
        self, user, subscription, server, every_line, step
    ):
        import stripe

        logging.getLogger("stripe").info("a call of the host")
        with pytest.raises(_pending()):
            (_request_erasure if step == "erase" else _close)(user)
        assert [line for line in every_line if SUB in line or CUS in line] == []
        assert any("is not confirmed" in line for line in every_line)
        assert "stripe: a call of the host" in every_line
        every_line.clear()
        with pytest.raises(stripe.StripeError):
            stripe.Subscription.modify("sub_host", api_key="sk_test_wire")
        assert any("sub_host" in line for line in every_line)

    def test_a_client_of_the_host_that_retries_a_dropped_connection(
        self, user, server, every_line, monkeypatch, configure
    ):
        import requests
        import stripe
        from requests.adapters import HTTPAdapter
        from urllib3.util.retry import Retry

        from stapel_billing.providers.stripe import StripeProvider

        session = requests.Session()
        session.mount("http://", HTTPAdapter(
            max_retries=Retry(total=2, allowed_methods=None, backoff_factor=0)))
        monkeypatch.setattr(stripe, "default_http_client", stripe.RequestsClient(session=session))
        configure(PAYMENT_PROVIDER=_path(StripeProvider),
                  STRIPE_LOOKUP_USES_SDK_HTTP_CLIENT=True)
        server.drops = True
        adapter = StripeProvider()
        with adapter.bounded_calls(), pytest.raises(stripe.APIConnectionError):
            adapter.cancel_subscription("sub_x")
        assert len(server.paths) == 3
        assert [line for line in every_line if "sub_x" in line] == []
        session.close()

    def test_an_httpx_client_is_not_logged_either(self):
        from stapel_billing.providers.stripe import _no_http_log

        logger, seen = logging.getLogger("httpcore.http11"), []
        handler = logging.Handler()
        handler.emit = seen.append
        logger.addHandler(handler)
        try:
            with _no_http_log():
                logger.critical("location: /v1/subscriptions/sub_x")
        finally:
            logger.removeHandler(handler)
        assert seen == []

    @pytest.mark.parametrize("bounded", [False, True])
    def test_no_call_of_the_adapter_is_logged(self, user, server, every_line, bounded):
        from stapel_billing.providers.stripe import StripeProvider

        adapter = StripeProvider()
        for call in (
            lambda: adapter.create_checkout_session(
                user=user, plan=None, package="starter",
                success_url="https://x.example", cancel_url="https://x.example"),
            lambda: adapter.create_portal_session(
                customer_id="cus_x", return_url="https://x.example"),
            lambda: adapter.expire_checkout_session("cs_x"),
            lambda: adapter.checkout_session_state("cs_x"),
            lambda: adapter.customer_exists("cus_x"),
            lambda: adapter.cancel_subscription("sub_x"),
            lambda: adapter.cancel_subscription_now("sub_x"),
            lambda: adapter.resume_subscription("sub_x"),
            lambda: adapter.fetch_subscription("sub_x"),
            lambda: adapter.fetch_invoice_payments(payment_intent="pi_x"),
        ):
            with adapter.bounded_calls() if bounded else contextlib.nullcontext():
                with contextlib.suppress(Exception):
                    call()
        for part in ("checkout/sessions", "billing_portal/sessions", "cs_x/expire",
                     "customers/cus_x", "subscriptions/sub_x", "invoice_payments"):
            assert any(part in path for path in server.paths), part
        assert [
            line for line in every_line
            if line.split(":")[0].split(".")[0] in ("stripe", "urllib3", "httpx", "httpcore")
        ] == []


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
