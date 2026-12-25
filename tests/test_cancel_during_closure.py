"""A customer who cancels while their account closure is open.

A cancelled closure turns the renewal on again only when the closure turned it
off. Once the customer has cancelled through ``POST subscription/cancel``, the
end of the renewal is their own decision and a restored account keeps it.
"""
from datetime import timedelta

import pytest

from stapel_billing.models import CancellationSurvey, ProviderGrant, Subscription
from stapel_billing.tests.test_account_closure import (  # noqa: F401 — fixtures
    STATE,
    SUB,
    T0,
    NoFetchProvider,
    _close,
    _path,
    _pending,
    _reopen,
    configure,
    subscription,
)

URL = "/billing/api/subscription/cancel"


def _records():
    return list(ProviderGrant.objects.filter(
        scope__startswith="closure_renewal").values_list("scope", flat=True))


def _close_as(user, how):
    """The closure turned the renewal off / lost the answer / was refused."""
    if how == "confirmed":
        _close(user)
        assert _records() == ["closure_renewal_off"]
        return
    STATE.faults["cancel_at_period_end"] = [how]
    with pytest.raises(_pending()):
        _close(user)
    assert _records() == ["closure_renewal_intent"]


@pytest.fixture(params=[False, True], ids=["survey-off", "survey-on"])
def survey(request, configure):  # noqa: F811
    configure(CANCEL_SURVEY=request.param, CANCEL_SURVEY_REQUIRED=request.param)
    return request.param


@pytest.mark.django_db
@pytest.mark.parametrize("redelivered", [False, True])
@pytest.mark.parametrize("how", ["confirmed", "timeout", "fail"])
def test_a_restored_account_keeps_the_customers_cancel(
    authed_client, user, subscription, survey, how, redelivered  # noqa: F811
):
    _close_as(user, how)
    response = authed_client.post(URL, {"reason": "quality"}, format="json")
    assert response.status_code == 200
    assert _records() == []
    if redelivered:
        _close(user)
    _reopen(user)
    assert STATE.ops("resume") == []
    assert STATE.subscriptions[SUB]["cancel_at_period_end"] is True
    subscription.refresh_from_db()
    assert subscription.cancel_at_period_end is True


@pytest.mark.django_db
@pytest.mark.parametrize("redelivered", [False, True])
def test_the_same_with_an_adapter_that_cannot_reread(
    authed_client, user, subscription, configure, redelivered  # noqa: F811
):
    configure(PAYMENT_PROVIDER=_path(NoFetchProvider))
    _close_as(user, "confirmed")
    assert authed_client.post(URL).status_code == 200
    if redelivered:
        _close(user)
    _reopen(user)
    assert STATE.ops("resume") == []
    assert STATE.subscriptions[SUB]["cancel_at_period_end"] is True


@pytest.mark.django_db
def test_a_cancel_while_the_closure_waits_for_the_provider(
    authed_client, user, subscription, configure  # noqa: F811
):
    """The closure's answer arrives after the customer's cancel."""
    def customer_cancels():
        STATE.on_cancel = None
        Subscription.objects.update(cancel_at_period_end=False)
        assert authed_client.post(URL).status_code == 200

    STATE.on_cancel = customer_cancels
    _close(user)
    assert _records() == []
    _reopen(user)
    assert STATE.ops("resume") == []


@pytest.mark.django_db
def test_a_replayed_key_is_the_customers_cancel_too(
    authed_client, user, subscription, configure  # noqa: F811
):
    configure(CANCEL_SURVEY=True)
    CancellationSurvey.objects.create(
        user=user, plan="pro", reason="quality", idempotency_key="k-1", cancelled_at=T0)
    _close_as(user, "confirmed")
    Subscription.objects.update(cancel_at_period_end=False, cancelled_at=None)
    assert authed_client.post(
        URL, {"reason": "quality", "idempotency_key": "k-1"}, format="json",
    ).status_code == 200
    _reopen(user)
    assert STATE.ops("resume") == []


@pytest.mark.django_db
@pytest.mark.parametrize("op", ["fetch", "cancel_at_period_end"])
def test_a_cancel_that_was_not_confirmed_changes_nothing_for_the_closure(
    authed_client, user, subscription, configure, op  # noqa: F811
):
    _close_as(user, "confirmed")
    if op == "cancel_at_period_end":
        configure(PAYMENT_PROVIDER=_path(NoFetchProvider))
    STATE.faults[op] = ["fail"]
    assert authed_client.post(URL).status_code == 502
    assert _records() == ["closure_renewal_off"]
    configure()
    _reopen(user)
    assert STATE.ops("resume") == [SUB]


@pytest.mark.django_db
def test_a_record_that_cannot_be_cleared_is_not_confirmed(
    authed_client, user, subscription, configure, monkeypatch  # noqa: F811
):
    from stapel_billing import account_closure

    _close_as(user, "confirmed")

    def locked(*args):
        raise account_closure.SubscriptionCancelPending("locked")

    with monkeypatch.context() as patched:
        patched.setattr(account_closure, "_apart", locked)
        assert authed_client.post(URL).status_code == 502
    assert authed_client.post(URL).status_code == 200
    assert _records() == []


@pytest.mark.django_db
def test_another_subscriptions_record_stays(
    authed_client, user, subscription, configure  # noqa: F811
):
    _close_as(user, "confirmed")
    ProviderGrant.objects.create(
        provider="local", scope="closure_renewal_off", external_id=f"{SUB}2:1")
    assert authed_client.post(URL).status_code == 200
    assert ProviderGrant.objects.get(
        scope__startswith="closure_renewal").external_id == f"{SUB}2:1"


@pytest.mark.django_db
def test_a_later_closure_is_its_own(
    authed_client, user, subscription, configure  # noqa: F811
):
    """The customer cancelled in the first closure, then resumed at the provider."""
    _close_as(user, "confirmed")
    assert authed_client.post(URL).status_code == 200
    _reopen(user)
    STATE.subscriptions[SUB]["cancel_at_period_end"] = False
    Subscription.objects.update(cancel_at_period_end=False, cancelled_at=None)
    _close(user, T0 + timedelta(days=60))
    _reopen(user, T0 + timedelta(days=61))
    assert STATE.ops("resume") == [SUB]
