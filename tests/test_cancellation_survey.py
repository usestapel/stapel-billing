"""The cancellation survey on ``POST subscription/cancel``.

Off by default. When on it is validated before the provider is asked, stored
in the transaction that marks the subscription, announced without the comment
text, exported and erased with the account.
"""
import json
import os
import threading
import uuid
from datetime import timedelta

import pytest
from django.core import checks as django_checks
from django.db import connection, connections, transaction
from django.utils import timezone

from stapel_billing.models import Subscription
from stapel_billing.providers.base import PaymentProvider

URL = "/billing/api/subscription/cancel"
CAPABILITIES = "/billing/api/capabilities"
EVENT = "subscription.cancellation_surveyed"
FUNCTION = "billing.get_cancellation_survey"

REQUIRED_KEY = "error.400.cancellation_survey_required"
INVALID_KEY = "error.400.cancellation_reason_invalid"
SHORT_KEY = "error.400.cancellation_comment_too_short"
LONG_KEY = "error.400.cancellation_comment_too_long"

DEFAULT_REASONS = [
    "quality", "price_or_limits", "no_longer_needed", "missing_features",
    "technical_issues", "switched_service", "other",
]


RENEWING = {"id": "sub_1", "status": "active", "cancel_at_period_end": False}
SET_TO_END = {**RENEWING, "cancel_at_period_end": True}
ENDED = {**RENEWING, "status": "canceled"}


class RecordingProvider(PaymentProvider):
    """Records every cancel and every read; can fail, or run a hook while it
    is answering a cancel. ``state`` is its one subscription: None when it
    knows none, an exception when the read fails."""

    name = "recording"
    cancelled: list = []
    reads: list = []
    state = None
    fail = False
    during = None

    def create_checkout_session(self, *, user, package, plan, success_url, cancel_url):
        raise NotImplementedError

    def create_portal_session(self, *, customer_id, return_url):
        raise NotImplementedError

    def cancel_subscription(self, subscription_id):
        cls = type(self)
        cls.cancelled.append(subscription_id)
        hook, cls.during = cls.during, None
        if hook is not None:
            hook()
        if cls.fail:
            raise RuntimeError("provider is down")
        cls.state = SET_TO_END

    def cancel_subscription_now(self, subscription_id):
        type(self).state = ENDED

    def fetch_subscription(self, subscription_id):
        cls = type(self)
        cls.reads.append(subscription_id)
        if isinstance(cls.state, Exception):
            raise cls.state
        return cls.state

    def verify_webhook(self, payload, signature):
        raise NotImplementedError


@pytest.fixture
def provider(settings):
    RecordingProvider.cancelled = []
    RecordingProvider.reads = []
    RecordingProvider.state = RENEWING
    RecordingProvider.fail = False
    RecordingProvider.during = None
    configure(settings)
    return RecordingProvider


def configure(settings, **survey):
    settings.STAPEL_BILLING = {
        "PAYMENT_PROVIDER": f"{__name__}.RecordingProvider",
        **survey,
    }


def survey_on(settings, *, required=False, comment_required=False, **extra):
    configure(
        settings,
        CANCEL_SURVEY=True,
        CANCEL_SURVEY_REQUIRED=required,
        CANCEL_SURVEY_COMMENT_REQUIRED=comment_required,
        **extra,
    )


@pytest.fixture
def events():
    """What the endpoint announced: ``[payload]``."""
    from stapel_core.comm import action_registry

    seen = []

    def bucket(event):
        seen.append(event.payload)

    action_registry.subscribe(EVENT, bucket)
    yield seen
    action_registry._subscribers[EVENT].remove(bucket)


@pytest.fixture
def sub(user, provider):
    return Subscription.objects.create(
        user=user, plan="pro", stripe_subscription_id="sub_1",
        stripe_customer_id="cus_1",
    )


def surveys(**filters):
    from stapel_billing.models import CancellationSurvey

    return CancellationSurvey.objects.filter(**filters)


def post(client, body=None):
    return client.post(URL, body, format="json")


def error_of(response):
    assert response.status_code == 400, response.content
    body = response.json()
    return body.get("localizable_error"), body.get("params")


def assert_nothing_happened(sub, provider):
    assert provider.cancelled == []
    sub.refresh_from_db()
    assert sub.cancelled_at is None and sub.cancel_at_period_end is False
    assert surveys().count() == 0


# ─── Off: the endpoint as it was ─────────────────────────────────────


@pytest.mark.django_db
@pytest.mark.parametrize("body", [
    None,
    b"",
    b"{not json",
    b'["a list"]',
    b'{"reason": "no_such_code", "comment": 5, "idempotency_key": ""}',
])
def test_off_the_body_is_ignored_and_the_answer_is_byte_identical(
    authed_client, sub, provider, body
):
    """The literal below is the answer of the release without the survey."""
    if body is None:
        response = authed_client.post(URL)
    else:
        response = authed_client.generic(
            "POST", URL, body, content_type="application/json"
        )
    sub.refresh_from_db()
    assert response.status_code == 200
    assert response.content == (
        '{"plan":"pro","status":"active","stripe_subscription_id":"sub_1",'
        '"current_period_start":null,"current_period_end":null,'
        f'"cancelled_at":"{sub.cancelled_at.isoformat()}",'
        '"cancel_at_period_end":true,"is_paid":true,"is_active":true}'
    ).encode()
    assert provider.cancelled == ["sub_1"]


@pytest.mark.django_db
def test_off_nothing_is_stored_or_announced(authed_client, sub, provider, events):
    assert post(authed_client, {"reason": "quality"}).status_code == 200
    assert surveys().count() == 0
    assert events == []


# ─── Required: refused before the provider is asked ──────────────────


@pytest.mark.django_db
@pytest.mark.parametrize("body", [
    None, {}, {"reason": ""}, {"reason": None}, {"reason": "   "},
    {"comment": "a comment without a reason"},
])
def test_required_without_a_reason_is_refused(authed_client, sub, provider, settings, body):
    survey_on(settings, required=True)
    assert error_of(post(authed_client, body)) == (
        REQUIRED_KEY, {"reasons": DEFAULT_REASONS})
    assert_nothing_happened(sub, provider)


@pytest.mark.django_db
def test_an_optional_survey_refuses_a_comment_without_a_reason(
    authed_client, sub, provider, settings
):
    survey_on(settings)
    assert error_of(post(authed_client, {"comment": "why not"})) == (
        REQUIRED_KEY, {"reasons": DEFAULT_REASONS})
    assert_nothing_happened(sub, provider)


@pytest.mark.django_db
def test_the_answer_is_trimmed_whatever_the_serializer_does(user, provider, settings):
    """A host may swap the request serializer for one that keeps whitespace."""
    from stapel_billing.cancellation import accept_answer, survey_config
    from stapel_billing.dto import SubscriptionCancelRequest

    survey_on(settings)
    answer = accept_answer(user, SubscriptionCancelRequest(
        reason=" quality ", comment="\n slow \t", idempotency_key=" k "), survey_config())
    assert (answer.reason, answer.comment, answer.idempotency_key) == ("quality", "slow", "k")


@pytest.mark.django_db
@pytest.mark.parametrize("required", [True, False])
def test_an_unknown_reason_is_refused(authed_client, sub, provider, settings, required):
    survey_on(settings, required=required, CANCEL_SURVEY_REASONS=["b_code", "a_code"])
    assert error_of(post(authed_client, {"reason": "quality"})) == (
        INVALID_KEY, {"reasons": ["b_code", "a_code"]})
    assert_nothing_happened(sub, provider)


@pytest.mark.django_db
@pytest.mark.parametrize("required", [True, False])
@pytest.mark.parametrize("comment", [
    None, "", "         \n\t       ", "123456789", "   123456789        ",
    "\N{GRINNING FACE}" * 9,
])
def test_a_comment_under_the_minimum_is_refused(
    authed_client, sub, provider, settings, comment, required
):
    survey_on(settings, required=required, comment_required=True)
    assert error_of(post(authed_client, {"reason": "quality", "comment": comment})) == (
        SHORT_KEY, {"min_length": 10})
    assert_nothing_happened(sub, provider)


@pytest.mark.django_db
def test_a_comment_over_the_maximum_is_refused(authed_client, sub, provider, settings):
    survey_on(settings, CANCEL_SURVEY_COMMENT_MAX_LENGTH=20)
    assert error_of(post(authed_client, {"reason": "quality", "comment": "x" * 21})) == (
        LONG_KEY, {"max_length": 20})
    assert_nothing_happened(sub, provider)


@pytest.mark.django_db
def test_the_limits_count_trimmed_characters(authed_client, sub, provider, settings):
    survey_on(settings, required=True, comment_required=True,
              CANCEL_SURVEY_COMMENT_MAX_LENGTH=10)
    comment = "\N{GRINNING FACE}" * 10
    response = post(authed_client, {"reason": "quality", "comment": f"  {comment}\n "})
    assert response.status_code == 200, response.content
    assert surveys().get().comment == comment


@pytest.mark.django_db
def test_a_short_comment_passes_while_the_comment_is_optional(
    authed_client, sub, provider, settings
):
    survey_on(settings, required=True)
    assert post(authed_client, {"reason": "quality", "comment": "meh"}).status_code == 200
    assert surveys().get().comment == "meh"


@pytest.mark.django_db
def test_an_unreadable_body_is_refused(authed_client, sub, provider, settings):
    survey_on(settings, required=True)
    for body in (b"{not json", b'["a list"]', b'{"reason": ["quality"]}'):
        response = authed_client.generic("POST", URL, body, content_type="application/json")
        assert response.status_code == 400, body
    assert_nothing_happened(sub, provider)


@pytest.mark.django_db
def test_the_existing_refusals_come_before_the_survey(authed_client, user, provider, settings):
    survey_on(settings, required=True)
    assert post(authed_client).status_code == 404
    Subscription.objects.create(user=user, plan="free")
    assert post(authed_client).status_code == 409


# ─── Stored with the cancel ──────────────────────────────────────────


@pytest.mark.django_db
def test_a_valid_survey_is_stored_and_announced(
    authed_client, user, sub, provider, settings, events
):
    survey_on(settings, required=True, comment_required=True)
    response = post(authed_client, {
        "reason": "price_or_limits", "comment": "  too expensive for me  "})
    assert response.status_code == 200, response.content
    assert set(response.json()) == {
        "plan", "status", "stripe_subscription_id", "current_period_start",
        "current_period_end", "cancelled_at", "cancel_at_period_end", "is_paid",
        "is_active",
    }
    sub.refresh_from_db()
    row = surveys().get()
    assert (row.user_id, row.plan, row.reason, row.comment) == (
        user.id, "pro", "price_or_limits", "too expensive for me")
    assert row.cancelled_at == sub.cancelled_at is not None
    assert provider.cancelled == ["sub_1"]

    assert events == [{
        "survey_id": str(row.id),
        "user_id": str(user.id),
        "plan": "pro",
        "reason": "price_or_limits",
        "has_comment": True,
        "cancelled_at": row.cancelled_at.isoformat(),
    }]
    assert "expensive for me" not in json.dumps(events[0])


@pytest.mark.django_db
def test_the_event_says_when_there_is_no_comment(
    authed_client, sub, provider, settings, events
):
    survey_on(settings)
    assert post(authed_client, {"reason": "quality", "comment": "  "}).status_code == 200
    assert events[0]["has_comment"] is False


@pytest.mark.django_db
@pytest.mark.parametrize("body", [None, {}, {"reason": "", "comment": " "}])
def test_optional_and_not_answered_cancels_as_before(
    authed_client, sub, provider, settings, events, body
):
    survey_on(settings, comment_required=True)
    assert post(authed_client, body).status_code == 200
    assert provider.cancelled == ["sub_1"]
    assert surveys().count() == 0 and events == []


@pytest.mark.django_db
def test_a_provider_failure_stores_nothing_and_the_same_body_works_again(
    authed_client, sub, provider, settings, events, caplog
):
    survey_on(settings, required=True)
    body = {"reason": "quality", "comment": "secret words", "idempotency_key": "k-1"}
    provider.fail = True
    response = post(authed_client, body)
    assert response.status_code == 502
    sub.refresh_from_db()
    assert sub.cancelled_at is None and sub.cancel_at_period_end is False
    assert surveys().count() == 0 and events == []
    assert "secret words" not in caplog.text

    provider.fail = False
    assert post(authed_client, body).status_code == 200
    assert surveys().count() == 1 and len(events) == 1


@pytest.mark.django_db
def test_the_survey_and_the_subscription_commit_together(
    authed_client, sub, provider, settings, monkeypatch
):
    """An announcement that fails rolls back the row and the local state."""
    from stapel_billing import cancellation

    survey_on(settings, required=True)

    def broken(*args, **kwargs):
        raise RuntimeError("outbox is down")

    monkeypatch.setattr(cancellation, "emit", broken)
    with pytest.raises(RuntimeError):
        post(authed_client, {"reason": "quality"})
    sub.refresh_from_db()
    assert sub.cancel_at_period_end is False and sub.cancelled_at is None
    assert surveys().count() == 0


# ─── Repeats ─────────────────────────────────────────────────────────


@pytest.mark.django_db
def test_a_repeated_cancel_does_nothing_twice(authed_client, sub, provider):
    first = authed_client.post(URL)
    second = authed_client.post(URL)
    assert (second.status_code, second.content) == (200, first.content)
    assert provider.cancelled == ["sub_1"]
    assert provider.reads == ["sub_1"]


@pytest.mark.django_db
@pytest.mark.parametrize("second_body", [
    {"reason": "price_or_limits", "comment": "another answer"},
    {"reason": "no_such_code"},
    None,
])
def test_the_first_answer_wins(
    authed_client, sub, provider, settings, events, second_body
):
    survey_on(settings, required=True)
    first = post(authed_client, {"reason": "quality", "comment": "the first one"})
    second = post(authed_client, second_body)
    assert (second.status_code, second.content) == (200, first.content)
    assert provider.cancelled == ["sub_1"]
    row = surveys().get()
    assert (row.reason, row.comment) == ("quality", "the first one")
    assert len(events) == 1


@pytest.mark.django_db
def test_a_cancel_set_elsewhere_stores_no_survey(authed_client, sub, provider, settings):
    """The provider's portal ended it; the webhook set the flag."""
    survey_on(settings, required=True)
    stamp = timezone.now() - timedelta(days=1)
    Subscription.objects.filter(pk=sub.pk).update(
        cancel_at_period_end=True, cancelled_at=stamp)
    provider.state = SET_TO_END
    assert post(authed_client, {"reason": "quality"}).status_code == 200
    sub.refresh_from_db()
    assert sub.cancelled_at == stamp
    assert provider.cancelled == [] and surveys().count() == 0


def _cancelled_yesterday(user, sub, *, survey=True):
    """The row says "set to end" since yesterday, with the answer given then."""
    stamp = timezone.now() - timedelta(days=1)
    Subscription.objects.filter(pk=sub.pk).update(
        cancel_at_period_end=True, cancelled_at=stamp)
    if survey:
        _row(user, reason="quality", idempotency_key="k-1", cancelled_at=stamp)
    return stamp


#: The survey off, or on with the first request replayed or another answer given.
REPEATS = [
    pytest.param(False, None, id="survey-off"),
    pytest.param(True, {"reason": "quality", "idempotency_key": "k-1"}, id="same-key"),
    pytest.param(True, {"reason": "other"}, id="another-answer"),
    pytest.param(True, None, id="no-body"),
]


@pytest.mark.django_db
@pytest.mark.parametrize("survey, body", REPEATS)
def test_a_repeat_cancels_again_when_the_provider_is_renewing(
    authed_client, user, sub, provider, settings, events, survey, body
):
    """Resumed at the provider and the webhook was lost."""
    if survey:
        survey_on(settings, required=True)
    stamp = _cancelled_yesterday(user, sub, survey=survey)
    response = post(authed_client, body)
    assert response.status_code == 200
    assert provider.cancelled == ["sub_1"]
    sub.refresh_from_db()
    assert sub.cancel_at_period_end is True
    assert sub.cancelled_at > stamp + timedelta(hours=23)
    assert response.json()["cancelled_at"] == sub.cancelled_at.isoformat()
    assert list(surveys().values_list("reason", "cancelled_at")) == (
        [("quality", stamp)] if survey else [])
    assert events == []


@pytest.mark.django_db
def test_a_repeat_after_a_portal_cancel_never_demands_an_answer(
    authed_client, user, sub, provider, settings, events
):
    survey_on(settings, required=True)
    _cancelled_yesterday(user, sub, survey=False)
    assert post(authed_client).status_code == 200
    assert provider.cancelled == ["sub_1"]
    assert surveys().count() == 0 and events == []


@pytest.mark.django_db
@pytest.mark.parametrize("survey, body", REPEATS)
@pytest.mark.parametrize("state", [SET_TO_END, ENDED, None], ids=["set-to-end", "ended", "missing"])
def test_a_repeat_changes_nothing_when_the_provider_will_not_renew(
    authed_client, user, sub, provider, settings, events, state, survey, body
):
    if survey:
        survey_on(settings, required=True)
    stamp = _cancelled_yesterday(user, sub, survey=survey)
    provider.state = state
    before = Subscription.objects.filter(pk=sub.pk).values().get()
    response = post(authed_client, body)
    assert response.status_code == 200
    assert response.json()["cancelled_at"] == stamp.isoformat()
    assert Subscription.objects.filter(pk=sub.pk).values().get() == before
    assert provider.cancelled == [] and events == []
    assert surveys().count() == int(survey)


@pytest.mark.django_db
@pytest.mark.parametrize("survey, body", REPEATS)
@pytest.mark.parametrize("state", [
    RuntimeError("timeout"), "not an object",
], ids=["failed", "unreadable"])
def test_a_repeat_is_not_confirmed_unmeasured(
    authed_client, user, sub, provider, settings, events, state, survey, body
):
    if survey:
        survey_on(settings, required=True)
    _cancelled_yesterday(user, sub, survey=survey)
    provider.state = state
    before = Subscription.objects.filter(pk=sub.pk).values().get()
    response = post(authed_client, body)
    assert (response.status_code, response.json()) == (502, {"status": "error"})
    assert Subscription.objects.filter(pk=sub.pk).values().get() == before
    assert provider.cancelled == [] and events == []
    assert surveys().count() == int(survey)


@pytest.mark.django_db
@pytest.mark.parametrize("survey, body", REPEATS)
def test_a_repeat_sends_the_cancel_again_when_the_adapter_cannot_read(
    authed_client, user, sub, provider, settings, events, survey, body
):
    """The cancel is idempotent; its answer is the only evidence there is."""
    if survey:
        survey_on(settings, required=True)
    stamp = _cancelled_yesterday(user, sub, survey=survey)
    provider.state = NotImplementedError("no re-read")
    response = post(authed_client, body)
    assert response.status_code == 200
    assert response.json()["cancelled_at"] == stamp.isoformat()
    assert provider.cancelled == ["sub_1"] and events == []
    sub.refresh_from_db()
    assert sub.cancel_at_period_end is True and sub.cancelled_at == stamp
    assert surveys().count() == int(survey)


@pytest.mark.django_db
@pytest.mark.parametrize("state", [
    RENEWING, NotImplementedError("no re-read")], ids=["renewing", "unsupported"])
def test_a_repeat_whose_cancel_fails_changes_nothing(
    authed_client, user, sub, provider, state
):
    _cancelled_yesterday(user, sub, survey=False)
    provider.state = state
    provider.fail = True
    before = Subscription.objects.filter(pk=sub.pk).values().get()
    assert post(authed_client).status_code == 502
    assert Subscription.objects.filter(pk=sub.pk).values().get() == before


@pytest.mark.django_db
def test_a_webhook_during_a_repeat_keeps_its_time(authed_client, user, sub, provider):
    _cancelled_yesterday(user, sub, survey=False)
    stamp = timezone.now() - timedelta(seconds=5)
    provider.during = lambda: Subscription.objects.filter(pk=sub.pk).update(
        cancelled_at=stamp)
    assert post(authed_client).status_code == 200
    sub.refresh_from_db()
    assert sub.cancelled_at == stamp


@pytest.mark.django_db(transaction=True)
def test_a_repeat_is_measured_under_atomic_requests(
    authed_client, sub, provider, monkeypatch
):
    monkeypatch.setitem(connection.settings_dict, "ATOMIC_REQUESTS", True)
    assert post(authed_client).status_code == 200
    assert post(authed_client).status_code == 200
    assert provider.cancelled == ["sub_1"]


@pytest.mark.django_db
def test_two_requests_at_once_store_the_first_answer(
    authed_client, sub, provider, settings, events
):
    """A second request completes while the provider answers the first."""
    survey_on(settings, required=True)
    provider.during = lambda: post(authed_client, {"reason": "quality"})
    response = post(authed_client, {"reason": "price_or_limits"})
    assert response.status_code == 200
    sub.refresh_from_db()
    row = surveys().get()
    assert row.reason == "quality" and row.cancelled_at == sub.cancelled_at
    assert response.json()["cancelled_at"] == sub.cancelled_at.isoformat()
    assert len(events) == 1


@pytest.mark.django_db
def test_a_webhook_that_overtakes_the_answer_does_not_lose_the_survey(
    authed_client, sub, provider, settings
):
    survey_on(settings, required=True)
    stamp = timezone.now() - timedelta(seconds=5)
    provider.during = lambda: Subscription.objects.filter(pk=sub.pk).update(
        cancel_at_period_end=True, cancelled_at=stamp)
    assert post(authed_client, {"reason": "quality"}).status_code == 200
    sub.refresh_from_db()
    assert sub.cancelled_at == stamp
    assert surveys().get().cancelled_at == stamp


@pytest.mark.django_db
def test_a_row_that_moved_to_another_subscription_is_not_marked(
    authed_client, sub, provider
):
    """A checkout replaced the subscription while the old one was cancelled."""
    provider.during = lambda: Subscription.objects.filter(pk=sub.pk).update(
        stripe_subscription_id="sub_2")
    assert authed_client.post(URL).status_code == 200
    sub.refresh_from_db()
    assert sub.stripe_subscription_id == "sub_2"
    assert sub.cancel_at_period_end is False and sub.cancelled_at is None


@pytest.mark.django_db
def test_an_account_erased_meanwhile_gets_no_survey(
    authed_client, user, sub, provider, settings
):
    from stapel_billing.gdpr import erase_subject

    survey_on(settings, required=True)
    provider.during = lambda: erase_subject("account", str(user.id))
    assert post(authed_client, {"reason": "quality"}).status_code == 200
    assert surveys().count() == 0


@pytest.mark.skipif(
    not os.environ.get("STAPEL_TEST_DATABASE_URL"),
    reason="needs a real Postgres: set STAPEL_TEST_DATABASE_URL",
)
@pytest.mark.django_db(transaction=True)
def test_the_row_lock_makes_a_racing_cancel_wait(authed_client, user, sub, provider, settings):
    """The first answer is written but not committed when the second arrives."""
    assert connection.vendor == "postgresql"
    survey_on(settings, required=True)
    asked = threading.Event()
    provider.during = asked.set
    responses = []

    def second():
        try:
            responses.append(post(authed_client, {"reason": "price_or_limits"}))
        finally:
            connections.close_all()

    worker = threading.Thread(target=second)
    stamp = timezone.now() - timedelta(minutes=1)
    with transaction.atomic():
        Subscription.objects.select_for_update().get(pk=sub.pk)
        worker.start()
        assert asked.wait(20)
        worker.join(0.5)
        assert worker.is_alive()
        Subscription.objects.filter(pk=sub.pk).update(
            cancel_at_period_end=True, cancelled_at=stamp)
        _row(user, cancelled_at=stamp)
    worker.join(20)
    assert responses[0].status_code == 200
    sub.refresh_from_db()
    assert sub.cancelled_at == stamp
    assert surveys().get().reason == "quality"


def _resume(sub):
    Subscription.objects.filter(pk=sub.pk).update(
        cancel_at_period_end=False, cancelled_at=None)


@pytest.mark.django_db
def test_a_cancel_after_a_resume_is_a_new_answer(
    authed_client, sub, provider, settings, events
):
    survey_on(settings, required=True)
    post(authed_client, {"reason": "quality"})
    _resume(sub)
    assert post(authed_client, {"reason": "price_or_limits"}).status_code == 200
    assert provider.cancelled == ["sub_1", "sub_1"]
    assert sorted(surveys().values_list("reason", flat=True)) == [
        "price_or_limits", "quality"]
    assert len(events) == 2


# ─── idempotency_key: the library's request-field convention ─────────


def _resumed_after_a_keyed_cancel(authed_client, sub, provider, settings):
    """The first request succeeded; the resume reached the local row too."""
    survey_on(settings, required=True)
    body = {"reason": "quality", "comment": "bye", "idempotency_key": "k-1"}
    assert post(authed_client, body).status_code == 200
    _resume(sub)
    provider.state, provider.cancelled = RENEWING, []
    return body


@pytest.mark.django_db
@pytest.mark.parametrize("state", [
    RENEWING, NotImplementedError("no re-read")], ids=["renewing", "unsupported"])
def test_a_replayed_key_cancels_again_after_a_resume(
    authed_client, sub, provider, settings, events, state
):
    body = _resumed_after_a_keyed_cancel(authed_client, sub, provider, settings)
    provider.state = state
    replay = post(authed_client, body)
    assert replay.status_code == 200
    assert replay.json()["cancel_at_period_end"] is True
    sub.refresh_from_db()
    assert sub.cancel_at_period_end is True and sub.cancelled_at is not None
    assert provider.cancelled == ["sub_1"]
    assert surveys().count() == 1 and len(events) == 1


@pytest.mark.django_db
def test_a_replayed_key_marks_a_row_that_missed_the_cancel(
    authed_client, sub, provider, settings, events
):
    """The provider says "set to end" while the row says "renewing"."""
    body = _resumed_after_a_keyed_cancel(authed_client, sub, provider, settings)
    provider.state = SET_TO_END
    replay = post(authed_client, body)
    assert replay.status_code == 200
    assert replay.json()["cancel_at_period_end"] is True
    sub.refresh_from_db()
    assert sub.cancel_at_period_end is True and sub.cancelled_at is not None
    assert provider.cancelled == []
    assert surveys().count() == 1 and len(events) == 1


@pytest.mark.django_db
def test_a_replayed_key_is_not_confirmed_unmeasured(
    authed_client, sub, provider, settings
):
    body = _resumed_after_a_keyed_cancel(authed_client, sub, provider, settings)
    provider.state = RuntimeError("timeout")
    assert post(authed_client, body).status_code == 502
    sub.refresh_from_db()
    assert sub.cancel_at_period_end is False and sub.cancelled_at is None
    assert provider.cancelled == [] and surveys().count() == 1


@pytest.mark.django_db
def test_a_key_reused_for_another_answer_is_refused(authed_client, sub, provider, settings):
    survey_on(settings, required=True)
    post(authed_client, {"reason": "quality", "idempotency_key": "k-1"})
    _resume(sub)
    response = post(authed_client, {"reason": "other", "idempotency_key": "k-1"})
    assert response.status_code == 409
    assert response.json()["localizable_error"] == "error.409.idempotency_key_reused"
    assert provider.cancelled == ["sub_1"] and surveys().count() == 1


@pytest.mark.django_db
def test_an_overlong_key_is_refused(authed_client, sub, provider, settings):
    survey_on(settings, required=True)
    key, _ = error_of(post(authed_client, {
        "reason": "quality", "idempotency_key": "k" * 256}))
    assert key == "error.400.idempotency_key_invalid"
    assert_nothing_happened(sub, provider)


@pytest.mark.django_db
def test_another_accounts_key_is_not_a_replay(
    authed_client, sub, provider, settings, django_user_model
):
    from stapel_billing.models import CancellationSurvey

    survey_on(settings, required=True)
    other = django_user_model.objects.create_user(username="o", email="o@example.com")
    CancellationSurvey.objects.create(
        user=other, plan="pro", reason="other", idempotency_key="k-1",
        cancelled_at=timezone.now())
    assert post(authed_client, {
        "reason": "quality", "idempotency_key": "k-1"}).status_code == 200
    assert provider.cancelled == ["sub_1"]


# ─── Capabilities ────────────────────────────────────────────────────


def _capability(client):
    body = client.get(CAPABILITIES).json()
    return body["cancel_survey"]


@pytest.mark.django_db
def test_capabilities_off(client, provider):
    assert _capability(client) == {
        "enabled": False, "required": False, "reasons": [],
        "comment_required": False, "comment_min_length": 0,
        "comment_max_length": 2000,
    }


@pytest.mark.django_db
def test_capabilities_on(client, provider, settings):
    survey_on(settings, required=True, comment_required=True,
              CANCEL_SURVEY_REASONS=["b_code", "a_code"])
    assert _capability(client) == {
        "enabled": True, "required": True, "reasons": ["b_code", "a_code"],
        "comment_required": True, "comment_min_length": 10,
        "comment_max_length": 2000,
    }


@pytest.mark.django_db
def test_capabilities_optional(client, provider, settings):
    survey_on(settings)
    assert _capability(client) == {
        "enabled": True, "required": False, "reasons": DEFAULT_REASONS,
        "comment_required": False, "comment_min_length": 0,
        "comment_max_length": 2000,
    }


@pytest.mark.django_db
def test_environment_text_is_read_as_what_it_says(client, provider, settings, monkeypatch):
    for key in ("CANCEL_SURVEY", "CANCEL_SURVEY_REQUIRED"):
        monkeypatch.setenv(key, "false")
    configure(settings)
    assert _capability(client)["enabled"] is False
    monkeypatch.setenv("CANCEL_SURVEY", "true")
    monkeypatch.setenv("CANCEL_SURVEY_COMMENT_REQUIRED", "yes")
    monkeypatch.setenv("CANCEL_SURVEY_REASONS", "ignored")
    monkeypatch.setenv("CANCEL_SURVEY_COMMENT_MIN_LENGTH", "3")
    configure(settings)
    assert _capability(client) == {
        "enabled": True, "required": False, "reasons": DEFAULT_REASONS,
        "comment_required": True, "comment_min_length": 3,
        "comment_max_length": 2000,
    }


@pytest.mark.django_db
def test_a_string_in_the_settings_dict_is_read_as_what_it_says(client, provider, settings):
    configure(settings, CANCEL_SURVEY="false")
    assert _capability(client)["enabled"] is False


@pytest.mark.django_db
def test_a_broken_configuration_never_blocks_a_cancel(
    authed_client, client, sub, provider, settings
):
    """No usable code: nobody could answer, so the survey counts as off."""
    survey_on(settings, required=True, CANCEL_SURVEY_REASONS=["Not A Code"])
    assert _capability(client)["enabled"] is False
    assert post(authed_client).status_code == 200


# ─── System check ────────────────────────────────────────────────────


def _findings():
    from stapel_billing.checks import check_cancel_survey

    return check_cancel_survey(None)


@pytest.mark.parametrize("config", [
    {},
    {"CANCEL_SURVEY": True},
    {"CANCEL_SURVEY": True, "CANCEL_SURVEY_REQUIRED": True,
     "CANCEL_SURVEY_COMMENT_REQUIRED": True, "CANCEL_SURVEY_REASONS": ("a", "b_2")},
    {"CANCEL_SURVEY_REASONS": []},
])
def test_the_check_passes_a_valid_configuration(settings, config):
    settings.STAPEL_BILLING = config
    assert _findings() == []


@pytest.mark.parametrize("config, names", [
    ({"CANCEL_SURVEY_REQUIRED": True}, "CANCEL_SURVEY_REQUIRED"),
    ({"CANCEL_SURVEY_COMMENT_REQUIRED": True}, "CANCEL_SURVEY_COMMENT_REQUIRED"),
    ({"CANCEL_SURVEY": True, "CANCEL_SURVEY_REASONS": []}, "CANCEL_SURVEY_REASONS"),
    ({"CANCEL_SURVEY": True, "CANCEL_SURVEY_REASONS": "quality"}, "CANCEL_SURVEY_REASONS"),
    ({"CANCEL_SURVEY": True, "CANCEL_SURVEY_REASONS": 5}, "CANCEL_SURVEY_REASONS"),
    ({"CANCEL_SURVEY": True, "CANCEL_SURVEY_REASONS": ["ok", "Not A Code"]}, "Not A Code"),
    ({"CANCEL_SURVEY": True, "CANCEL_SURVEY_REASONS": ["a" * 65]}, "CANCEL_SURVEY_REASONS"),
    ({"CANCEL_SURVEY": True, "CANCEL_SURVEY_REASONS": ["ok", "ok"]}, "CANCEL_SURVEY_REASONS"),
    ({"CANCEL_SURVEY": True, "CANCEL_SURVEY_COMMENT_MIN_LENGTH": 0},
     "CANCEL_SURVEY_COMMENT_MIN_LENGTH"),
    ({"CANCEL_SURVEY": True, "CANCEL_SURVEY_COMMENT_MAX_LENGTH": "many"},
     "CANCEL_SURVEY_COMMENT_MAX_LENGTH"),
    ({"CANCEL_SURVEY": True, "CANCEL_SURVEY_COMMENT_MIN_LENGTH": 30,
      "CANCEL_SURVEY_COMMENT_MAX_LENGTH": 20}, "CANCEL_SURVEY_COMMENT_MAX_LENGTH"),
])
def test_the_check_refuses_an_invalid_configuration(settings, config, names):
    settings.STAPEL_BILLING = config
    found = _findings()
    assert [f.id for f in found] == ["stapel_billing.E117"]
    assert found[0].level == django_checks.ERROR
    assert names in found[0].msg


def test_the_check_is_registered():
    from stapel_billing.checks import check_cancel_survey

    assert check_cancel_survey in django_checks.registry.registry.get_checks()


# ─── billing.get_cancellation_survey ─────────────────────────────────


@pytest.mark.django_db
def test_the_function_returns_one_survey_with_its_comment(
    authed_client, user, sub, provider, settings
):
    from stapel_core.comm import call

    survey_on(settings)
    post(authed_client, {"reason": "quality", "comment": "it is slow"})
    row = surveys().get()
    assert call(FUNCTION, {"survey_id": str(row.id)}) == {
        "ok": True,
        "survey": {
            "survey_id": str(row.id), "user_id": str(user.id), "plan": "pro",
            "reason": "quality", "comment": "it is slow",
            "cancelled_at": row.cancelled_at.isoformat(),
        },
        "reason": None,
    }


@pytest.mark.django_db
@pytest.mark.parametrize("survey_id", [str(uuid.uuid4()), "not-a-uuid"])
def test_the_function_answers_an_unknown_id(survey_id):
    from stapel_billing.cancellation import get_cancellation_survey

    assert get_cancellation_survey({"survey_id": survey_id}) == {
        "ok": False, "survey": None, "reason": "survey_not_found"}


# ─── Personal data ───────────────────────────────────────────────────


def _row(user, **extra):
    from stapel_billing.models import CancellationSurvey

    return CancellationSurvey.objects.create(**{
        "user": user, "plan": "pro", "reason": "quality", "comment": "about me",
        "cancelled_at": timezone.now(), **extra})


@pytest.mark.django_db
def test_the_export_includes_the_survey(user):
    from stapel_billing.gdpr import BillingGDPRProvider

    row = _row(user)
    assert BillingGDPRProvider().export(user.id)["cancellation_surveys"] == [{
        "plan": "pro", "reason": "quality", "comment": "about me",
        "cancelled_at": row.cancelled_at.isoformat(),
    }]


@pytest.mark.django_db
def test_erasure_deletes_only_the_subjects_surveys(user, django_user_model):
    from stapel_billing.gdpr import erase_subject

    other = django_user_model.objects.create_user(username="o", email="o@example.com")
    _row(user)
    _row(user)
    kept = _row(other)
    assert erase_subject("account", str(user.id))["cancellation_surveys"] == 2
    assert list(surveys()) == [kept]
    assert erase_subject("account", str(user.id))["cancellation_surveys"] == 0


@pytest.mark.django_db
def test_a_merge_moves_the_surveys(user, django_user_model):
    from stapel_billing.services import merge_wallets

    survivor = django_user_model.objects.create_user(username="s", email="s@example.com")
    _row(user)
    merge_wallets(from_user_id=str(user.id), into_user_id=str(survivor.id))
    assert surveys().get().user_id == survivor.id


# ─── Admin and migration ─────────────────────────────────────────────


@pytest.mark.django_db
def test_the_admin_is_read_only(rf, django_user_model):
    from django.contrib import admin

    from stapel_billing.models import CancellationSurvey

    model_admin = admin.site._registry[CancellationSurvey]
    request = rf.get("/")
    request.user = django_user_model.objects.create_superuser(
        username="root", email="root@example.com", password="x")
    assert model_admin.has_add_permission(request) is False
    assert model_admin.has_change_permission(request) is False
    assert model_admin.has_delete_permission(request) is False


@pytest.mark.django_db(transaction=True)
def test_the_migration_applies_on_the_previous_state(settings):
    """0018 on a 0017-shaped database; it only adds a table."""
    from django.db.migrations.loader import MigrationLoader

    from stapel_billing.models import CancellationSurvey

    settings.MIGRATION_MODULES = {"users": None}
    loader = MigrationLoader(connection)
    before = loader.project_state(("billing", "0017_erasure_salt_and_release"))
    migration = loader.get_migration("billing", "0018_cancellation_survey")
    assert [type(op).__name__ for op in migration.operations] == ["CreateModel"]
    table = CancellationSurvey._meta.db_table
    with connection.schema_editor() as editor:
        editor.delete_model(CancellationSurvey)
    assert table not in connection.introspection.table_names()
    with connection.schema_editor() as editor:
        migration.apply(before, editor)
    assert table in connection.introspection.table_names()
    assert surveys().count() == 0
