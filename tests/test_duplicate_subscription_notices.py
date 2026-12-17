"""The duplicate-subscription letter: never claimed without delivery, re-requested once.

stapel-notifications drops a request whose type it does not register, after
the bus has accepted it. So the send-once claim is taken only when that
drop cannot happen in this process (``_claim_and_send``), W114 says so at
``manage.py check``, and ``manage.py billing_request_duplicate_notices``
requests the letters still owed once the type is registered. Every run of
it is idempotent: one letter per duplicate.
"""
import sys
import types
from datetime import timedelta

import pytest
from django.core.management import CommandError, call_command
from django.utils import timezone

from stapel_billing import services
from stapel_billing.models import LotSource, ProviderGrant, TransactionType

from .test_duplicate_subscriptions import (  # noqa: F401 — the autouse provider
    A,
    B,
    CUS_A,
    CUS_B,
    DUP,
    LOCAL,
    _Notifier,
    checkout,
    local_row,
    post,
    provider,
    provider_subscription,
    renewal,
    reviews,
    two_renewing,
)

LETTER = "billing.duplicate_subscription"
NOTIFY = "notify"
NOTIFY_DUP = "notify_duplicate_subscription"
REQUESTED = (
    "billing.payment_succeeded",
    "billing.payment_failed",
    "billing.subscription_ending",
    LETTER,
)


def letter_claims():
    return sorted(
        ProviderGrant.objects.filter(provider=NOTIFY, scope=NOTIFY_DUP).values_list(
            "external_id", flat=True
        )
    )


class _Registry:
    """A stapel-notifications importable in this process, its registry set by the test."""

    def __init__(self, monkeypatch):
        self.types = set(REQUESTED) - {LETTER}
        self.broken = False
        module = types.ModuleType("stapel_notifications")
        module.registered_types = self.registered_types
        monkeypatch.setitem(sys.modules, "stapel_notifications", module)

    def registered_types(self):
        if self.broken:
            raise RuntimeError("settings not ready")
        return sorted(self.types)


@pytest.fixture
def notifier(monkeypatch):
    recorder = _Notifier()
    monkeypatch.setattr("stapel_core.notifications.request_notification", recorder)
    return recorder


@pytest.fixture
def registry(monkeypatch):
    return _Registry(monkeypatch)


@pytest.fixture
def remote_notifications(monkeypatch):
    """stapel-notifications is not importable here: it runs in another service."""
    monkeypatch.setitem(sys.modules, "stapel_notifications", None)


def duplicate(api_client, user, capture, *, seed):
    two_renewing(user, row_plan="pro")
    with capture(execute=True):
        post(api_client, checkout(user, seed=seed, plan="team"))
    assert reviews() == [A]


# ─── W114 ───────────────────────────────────────────────────


class TestTheCheck:
    @staticmethod
    def check():
        from stapel_billing.checks import check_requested_notification_types

        return check_requested_notification_types(None)

    def test_silent_when_stapel_notifications_is_not_in_this_process(
        self, remote_notifications
    ):
        assert self.check() == []

    def test_fires_for_a_requested_type_it_does_not_register(self, registry):
        (warning,) = self.check()
        assert warning.id == "stapel_billing.W114"
        assert LETTER in warning.msg
        assert "another service" in warning.hint

    def test_silent_when_every_requested_type_is_registered(self, registry):
        registry.types.add(LETTER)
        assert self.check() == []

    def test_silent_when_the_registry_cannot_be_read(self, registry):
        registry.broken = True
        assert self.check() == []


# ─── The claim is taken only for a letter that can be delivered ───


@pytest.mark.django_db
class TestNoClaimForALetterThatWouldBeDropped:
    def test_an_unregistered_type_takes_no_claim_and_sends_nothing(
        self, api_client, user, registry, notifier, caplog,
        django_capture_on_commit_callbacks,
    ):
        with caplog.at_level("ERROR", logger="stapel_billing.actions"):
            duplicate(api_client, user, django_capture_on_commit_callbacks, seed="unreg")

        assert notifier.of(LETTER) == []
        assert letter_claims() == []
        assert any(LETTER in r.getMessage() for r in caplog.records)

    def test_once_registered_the_command_requests_it_once(
        self, api_client, user, registry, notifier, django_capture_on_commit_callbacks,
    ):
        duplicate(api_client, user, django_capture_on_commit_callbacks, seed="later")
        assert notifier.of(LETTER) == [] and letter_claims() == []
        registry.types.add(LETTER)

        call_command("billing_request_duplicate_notices")
        call_command("billing_request_duplicate_notices")

        (letter,) = notifier.of(LETTER)
        assert letter["user_id"] == str(user.id)
        assert letter["variables"]["kept_item_name"] == "Team"
        assert letter["variables"]["loser_item_name"] == "Pro"
        assert letter_claims() == [A]

    def test_the_command_does_not_request_while_the_type_is_unregistered(
        self, api_client, user, registry, notifier, django_capture_on_commit_callbacks,
    ):
        duplicate(api_client, user, django_capture_on_commit_callbacks, seed="still")

        call_command("billing_request_duplicate_notices")

        assert notifier.of(LETTER) == [] and letter_claims() == []

    def test_a_dry_run_sends_and_writes_nothing(
        self, api_client, user, registry, notifier, capsys,
        django_capture_on_commit_callbacks,
    ):
        duplicate(api_client, user, django_capture_on_commit_callbacks, seed="dry")
        registry.types.add(LETTER)

        call_command("billing_request_duplicate_notices", "--dry-run")

        assert notifier.of(LETTER) == [] and letter_claims() == []
        assert A in capsys.readouterr().out

    def test_a_refused_request_leaves_the_letter_owed(
        self, api_client, user, registry, notifier, django_capture_on_commit_callbacks,
        monkeypatch,
    ):
        duplicate(api_client, user, django_capture_on_commit_callbacks, seed="refused")
        registry.types.add(LETTER)
        monkeypatch.setattr(
            "stapel_core.notifications.request_notification", lambda *a, **kw: False
        )

        with pytest.raises(CommandError):
            call_command("billing_request_duplicate_notices")

        assert letter_claims() == []


# ─── A letter requested from a separate notifications service ───


@pytest.mark.django_db
class TestRequestedBefore:
    def test_a_claim_older_than_the_cutoff_is_requested_again_once(
        self, api_client, user, remote_notifications, notifier,
        django_capture_on_commit_callbacks,
    ):
        duplicate(api_client, user, django_capture_on_commit_callbacks, seed="remote")
        assert len(notifier.of(LETTER)) == 1 and letter_claims() == [A]
        cutoff = timezone.now().isoformat()

        call_command("billing_request_duplicate_notices", "--requested-before", cutoff)
        call_command("billing_request_duplicate_notices", "--requested-before", cutoff)

        assert len(notifier.of(LETTER)) == 2
        assert letter_claims() == [A]

    def test_without_the_cutoff_a_requested_letter_is_not_requested_again(
        self, api_client, user, remote_notifications, notifier,
        django_capture_on_commit_callbacks,
    ):
        duplicate(api_client, user, django_capture_on_commit_callbacks, seed="once")

        call_command("billing_request_duplicate_notices")

        assert len(notifier.of(LETTER)) == 1

    def test_every_request_for_one_loser_carries_the_same_dedup_key(
        self, api_client, user, remote_notifications, notifier,
        django_capture_on_commit_callbacks,
    ):
        duplicate(api_client, user, django_capture_on_commit_callbacks, seed="dedup")
        cutoff = timezone.now().isoformat()

        call_command("billing_request_duplicate_notices", "--requested-before", cutoff)

        first, again = notifier.of(LETTER)
        assert first["dedup_key"] == again["dedup_key"] == f"{LETTER}:{A}"

    def test_a_claim_taken_after_the_cutoff_by_a_second_run_is_not_deleted(
        self, api_client, user, remote_notifications, notifier, monkeypatch,
        django_capture_on_commit_callbacks,
    ):
        """The run's snapshot says stale; the row it would delete is a newer one."""
        from stapel_billing.actions import _request_owed_duplicate_notices

        duplicate(api_client, user, django_capture_on_commit_callbacks, seed="race")
        old_claim = ProviderGrant.objects.get(provider=NOTIFY, scope=NOTIFY_DUP)
        cutoff = timezone.now()
        real_payload = services._duplicate_letter_payload

        def a_second_run_requests_it_meanwhile(loser, recorded_at):
            ProviderGrant.objects.filter(pk=old_claim.pk).delete()
            ProviderGrant.objects.create(provider=NOTIFY, scope=NOTIFY_DUP, external_id=loser)
            return real_payload(loser, recorded_at)

        monkeypatch.setattr(services, "_duplicate_letter_payload",
                            a_second_run_requests_it_meanwhile)

        results = _request_owed_duplicate_notices(requested_before=cutoff)

        assert [outcome for _, _, outcome in results] == ["already_requested"]
        assert len(notifier.of(LETTER)) == 1
        (claim,) = ProviderGrant.objects.filter(provider=NOTIFY, scope=NOTIFY_DUP)
        assert claim.pk != old_claim.pk and claim.created_at >= cutoff

    def test_a_claim_newer_than_the_cutoff_is_skipped_before_any_delete(
        self, api_client, user, remote_notifications, notifier,
        django_capture_on_commit_callbacks,
    ):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from stapel_billing.actions import _request_owed_duplicate_notices

        cutoff = timezone.now() - timedelta(minutes=1)
        duplicate(api_client, user, django_capture_on_commit_callbacks, seed="newer")

        with CaptureQueriesContext(connection) as queries:
            results = _request_owed_duplicate_notices(requested_before=cutoff)

        assert results == []
        assert not [q for q in queries if q["sql"].lstrip().upper().startswith("DELETE")]
        assert len(notifier.of(LETTER)) == 1 and letter_claims() == [A]

    @pytest.mark.parametrize("ended", ["cancelled", "period_over"])
    def test_a_later_letter_names_no_plan_that_no_longer_continues(
        self, api_client, user, remote_notifications, notifier, ended,
        django_capture_on_commit_callbacks,
    ):
        from stapel_billing.models import Subscription

        duplicate(api_client, user, django_capture_on_commit_callbacks, seed=f"gone-{ended}")
        assert notifier.of(LETTER)[0]["variables"]["kept_item_name"] == "Team"
        kept = Subscription.objects.get(user=user)
        assert (kept.plan, kept.stripe_subscription_id) == ("team", B)
        if ended == "cancelled":
            Subscription.objects.filter(pk=kept.pk).update(status="cancelled")
        else:
            Subscription.objects.filter(pk=kept.pk).update(
                current_period_end=timezone.now() - timedelta(days=1))
        cutoff = timezone.now().isoformat()

        call_command("billing_request_duplicate_notices", "--requested-before", cutoff)

        again = notifier.of(LETTER)[1]
        assert "kept_item_name" not in again["variables"]
        assert again["variables"]["loser_item_name"] == "Pro"

    def test_a_cutoff_in_the_future_is_refused(self, remote_notifications):
        later = (timezone.now() + timedelta(minutes=5)).isoformat()
        with pytest.raises(CommandError):
            call_command("billing_request_duplicate_notices", "--requested-before", later)


# ─── What the library does not owe ─────────────────────────


@pytest.mark.django_db
class TestNotOwed:
    def test_a_duplicate_recorded_by_a_person_gets_no_letter(
        self, api_client, user, registry, notifier, django_capture_on_commit_callbacks,
    ):
        registry.types.add(LETTER)
        provider_subscription(A, customer=CUS_A)
        local_row(user, sub_id=B, customer=CUS_B, plan="team")
        services.credit(user=user, credits=300, type=TransactionType.SUBSCRIPTION_BONUS,
                        source=LotSource.SUBSCRIPTION, amount_cents=1500,
                        metadata={"plan": "pro", "stripe_subscription_id": A})
        services.record_duplicate_subscription(A, actor=user, note="found by the report")
        # Its next renewal is booked against the recorded duplicate.
        with django_capture_on_commit_callbacks(execute=True):
            post(api_client, renewal("person-1", sub_id=A))
        assert ProviderGrant.objects.filter(provider=LOCAL, scope=DUP).count() == 1

        call_command("billing_request_duplicate_notices")

        assert notifier.of(LETTER) == [] and letter_claims() == []

    def test_a_renewal_found_duplicate_names_no_kept_subscription_that_ended(
        self, api_client, user, registry, notifier, django_capture_on_commit_callbacks,
    ):
        from stapel_core.comm import action_registry

        provider_subscription(A, customer=CUS_A)
        local_row(user, sub_id=B, customer=CUS_B, plan="team", status="cancelled")
        services.credit(user=user, credits=300, type=TransactionType.SUBSCRIPTION_BONUS,
                        source=LotSource.SUBSCRIPTION, amount_cents=1500,
                        metadata={"plan": "pro", "stripe_subscription_id": A})
        detected = []
        action_registry.subscribe("subscription.duplicate_detected", detected.append)
        try:
            with django_capture_on_commit_callbacks(execute=True):
                post(api_client, renewal("ended-kept", sub_id=A))
        finally:
            handlers = action_registry._subscribers.get("subscription.duplicate_detected", [])
            if detected.append in handlers:
                handlers.remove(detected.append)

        assert reviews() == [A]
        (fact,) = [e.payload for e in detected]
        assert (fact.get("kept_subscription_id"), fact.get("kept_plan")) == (None, None)

    def test_a_duplicate_found_at_a_renewal_is_not_owed_a_letter(
        self, api_client, user, registry, notifier, django_capture_on_commit_callbacks,
    ):
        provider_subscription(A, customer=CUS_A)
        local_row(user, sub_id=B, customer=CUS_B, plan="team")
        services.credit(user=user, credits=300, type=TransactionType.SUBSCRIPTION_BONUS,
                        source=LotSource.SUBSCRIPTION, amount_cents=1500,
                        metadata={"plan": "pro", "stripe_subscription_id": A})
        with django_capture_on_commit_callbacks(execute=True):
            post(api_client, renewal("renewal-found", sub_id=A))
        assert reviews() == [A]
        registry.types.add(LETTER)

        call_command("billing_request_duplicate_notices")

        assert notifier.of(LETTER) == [] and letter_claims() == []
