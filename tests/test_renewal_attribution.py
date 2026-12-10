"""Which payment a refund or a dispute returns money from.

A renewal's ledger row used to record only its invoice, and on current
provider API versions neither a charge nor a dispute names the invoice it
paid. So the money facts are tied to a renewal through two more keys on its
row, read ONLY by the fact attribution: the clawback still matches the keys
it always matched, and whether a refunded renewal gives its credits back is
not decided here.

A customer match alone ties nothing: the same provider account may sell
things this library never sold.
"""

import logging

import pytest

from stapel_billing import services
from stapel_billing.models import (
    LotSource,
    Transaction,
    TransactionType,
    Wallet,
)

from . import money_events
from .money_events import (
    _dispute_event,
    _invoice_event,
    _paid_through,
    _payloads,
    _post,
    _refund_event,
    _subscription,
    sid,
)

_json_provider = pytest.fixture(autouse=True)(money_events.json_provider)
facts = pytest.fixture(money_events.record_facts)


def _renewal(api_client, user, *, seed, **payment):
    sub = _subscription(user, plan="pro", seed=seed)
    _post(api_client, _invoice_event(sub, seed=f"renewal:{seed}", **payment))
    return sub, Transaction.objects.get(metadata__stripe_invoice_id=sid("in", f"renewal:{seed}"))


def _balance(user):
    wallet = services.get_or_create_wallet(user)
    wallet.refresh_from_db()
    return wallet.balance


@pytest.mark.django_db
class TestRenewalDisputesAndRefunds:
    def test_a_lost_dispute_on_a_plan_renewal_is_announced(self, api_client, user, facts):
        _sub, renewal = _renewal(
            api_client, user, seed="disputed", **_paid_through(sid("pi", "disputed"))
        )
        _post(api_client, _dispute_event(
            seed="disputed", status="needs_response", event_type="charge.dispute.created",
            amount=1500,
        ))
        _post(api_client, _dispute_event(seed="disputed", status="lost", amount=1500))

        [payload] = _payloads(facts["payment.refunded"])
        assert payload["refund_kind"] == "dispute"
        assert payload["transaction_id"] == str(renewal.id)
        assert payload["plan"] == "pro"
        assert payload["refund_amount_minor"] == 1500
        assert payload["full"] is True

    def test_a_dispute_on_a_legacy_shaped_renewal_is_announced(self, api_client, user, facts):
        _sub, renewal = _renewal(
            api_client, user, seed="legacy",
            charge=sid("ch", "legacy"), payment_intent=sid("pi", "legacy"),
        )
        _post(api_client, _dispute_event(seed="legacy", status="lost", amount=1500))

        [payload] = _payloads(facts["payment.refunded"])
        assert payload["transaction_id"] == str(renewal.id)

    def test_a_renewal_refund_is_announced_and_its_credits_stay(self, api_client, user, facts):
        """Characterisation of the clawback, before and after the new keys:
        a renewal charge that names no invoice claws nothing back."""
        _sub, renewal = _renewal(
            api_client, user, seed="refunded", **_paid_through(sid("pi", "refunded"))
        )
        assert _balance(user) == 300

        _post(api_client, _refund_event(seed="refunded", amount=1500, refunded=1500))

        assert _balance(user) == 300
        assert not Transaction.objects.filter(type=TransactionType.REFUND).exists()
        [payload] = _payloads(facts["payment.refunded"])
        assert payload["transaction_id"] == str(renewal.id)

    def test_the_attribution_keys_are_not_clawback_keys(self, api_client, user):
        _sub, renewal = _renewal(
            api_client, user, seed="keys", **_paid_through(sid("pi", "keys"))
        )

        assert renewal.metadata["paid_by_payment_intent"] == sid("pi", "keys")
        named = {"charge": sid("ch", "keys"), "payment_intent": sid("pi", "keys")}
        assert services._grant_transactions(named) == []
        assert [t.id for t in services._payment_transactions(named)] == [renewal.id]


@pytest.mark.django_db
class TestAttributionNeedsSomethingWeSold:
    def test_a_foreign_charge_of_a_known_customer_is_not_announced(
        self, api_client, user, facts, caplog
    ):
        sub = _subscription(user, plan="pro", seed="foreign")
        caplog.set_level(logging.WARNING, logger="stapel_billing.services")

        _post(api_client, _refund_event(
            seed="foreign", amount=4900, refunded=4900, customer=sub.stripe_customer_id
        ))

        assert facts["payment.refunded"] == []
        assert sum("cannot attribute" in r.getMessage() for r in caplog.records) == 1

    def test_an_old_renewal_is_still_found_by_the_invoice_its_charge_names(
        self, api_client, user, facts
    ):
        """A row written before the attribution keys existed, refunded on an
        API version whose charge still names its invoice."""
        sub = _subscription(user, plan="pro", seed="old")
        old = services.credit(
            user=user, credits=300, type=TransactionType.SUBSCRIPTION_BONUS,
            source=LotSource.SUBSCRIPTION, amount_cents=1500,
            metadata={
                "plan": "pro",
                "stripe_subscription_id": sub.stripe_subscription_id,
                "stripe_invoice_id": sid("in", "old"),
            },
        )

        _post(api_client, _refund_event(
            seed="old", amount=1500, refunded=1500, invoice=sid("in", "old"),
        ))

        [payload] = _payloads(facts["payment.refunded"])
        assert payload["transaction_id"] == str(old.id)

    def test_a_charge_naming_a_known_subscription_is_announced_without_a_wallet(
        self, api_client, user, facts
    ):
        sub = _subscription(user, plan="pro", seed="walletless")

        _post(api_client, _refund_event(
            seed="walletless", amount=1500, refunded=1500,
            invoice={"id": sid("in", "walletless"), "subscription": sub.stripe_subscription_id},
        ))

        [payload] = _payloads(facts["payment.refunded"])
        assert payload["user_id"] == str(user.id)
        assert "transaction_id" not in payload
        assert not Wallet.objects.filter(user=user).exists()
