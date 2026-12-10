"""``payment.completed`` is every payment, and says which kind it was.

A host that reports revenue needs a fact for every invoice that took money
-- including one for a plan that bundles no credits, which used to write
nothing and announce nothing -- and needs to tell a renewal from an upgrade
or a manual charge.
"""

import pytest
from stapel_billing import services
from stapel_billing.models import (
    CreditLot,
    LotSource,
    Subscription,
    Transaction,
    TransactionType,
)

from . import money_events
from .money_events import (
    _invoice_event,
    _payloads,
    _plan_checkout_event,
    _post,
    _redeliver,
    _subscription,
    sid,
)
from .plans import HOST_PLAN

_json_provider = pytest.fixture(autouse=True)(money_events.json_provider)
facts = pytest.fixture(money_events.record_facts)


# ─── A renewal says which kind of invoice it was ─────────────────────


@pytest.mark.django_db
class TestInvoiceReason:
    def test_renewal_fact_and_row_carry_billing_reason_attempt_and_invoice(
        self, api_client, user, facts
    ):
        sub = _subscription(user, plan="pro")
        event = _invoice_event(sub, seed="cycle", attempt_count=2)

        _post(api_client, event)

        [payload] = _payloads(facts["payment.completed"])
        invoice_id = sid("in", "cycle")
        assert payload["billing_reason"] == "subscription_cycle"
        assert payload["attempt_count"] == 2
        assert payload["invoice_id"] == invoice_id
        row = Transaction.objects.get(pk=payload["transaction_id"])
        assert row.metadata["billing_reason"] == "subscription_cycle"
        assert row.metadata["attempt_count"] == 2
        assert row.metadata["stripe_invoice_id"] == invoice_id

    def test_a_manual_invoice_is_told_apart_from_a_cycle(self, api_client, user, facts):
        sub = _subscription(user, plan="pro")

        _post(api_client, _invoice_event(sub, seed="manual", billing_reason="manual"))

        [payload] = _payloads(facts["payment.completed"])
        assert payload["billing_reason"] == "manual"

    def test_the_checkout_payment_says_it_opened_the_subscription(
        self, api_client, user, facts
    ):
        _post(api_client, _plan_checkout_event(user, plan="pro", amount_total=1500, seed="open"))

        [payload] = _payloads(facts["payment.completed"])
        assert payload["billing_reason"] == "subscription_create"
        assert payload["invoice_id"] == sid("in", "first:open")
        row = Transaction.objects.get(pk=payload["transaction_id"])
        assert row.metadata["billing_reason"] == "subscription_create"


# ─── A paid invoice that grants no credits is still money received ────


@pytest.mark.django_db
class TestPaymentWithoutCredits:
    def test_a_zero_credit_renewal_is_announced_with_a_ledger_row(
        self, api_client, user, facts
    ):
        sub = _subscription(user, plan=HOST_PLAN)
        services.credit(
            user=user, credits=40, type=TransactionType.CREDIT_PURCHASE,
            source=LotSource.PURCHASE, amount_cents=400,
        )

        _post(api_client, _invoice_event(sub, seed="starter", amount_paid=900))

        [payload] = _payloads(facts["payment.completed"])
        assert payload["amount_cents"] == 900
        assert payload["plan"] == HOST_PLAN
        assert payload["billing_reason"] == "subscription_cycle"
        row = Transaction.objects.get(pk=payload["transaction_id"])
        assert row.type == TransactionType.SUBSCRIPTION_BONUS
        assert row.credits_delta == 0
        assert row.amount_cents == 900
        assert row.lot_id is None
        assert row.balance_after == 40
        assert CreditLot.objects.filter(wallet=row.wallet).count() == 1
        assert services.reconcile_wallet_balances() == []

    def test_both_provider_events_for_one_invoice_announce_it_once(
        self, api_client, user, facts
    ):
        sub = _subscription(user, plan=HOST_PLAN)
        paid = _invoice_event(sub, seed="twins", amount_paid=900)
        succeeded = _invoice_event(
            sub, seed="twins", amount_paid=900, event_type="invoice.payment_succeeded"
        )

        _post(api_client, paid)
        _post(api_client, succeeded)
        _redeliver(api_client, paid)

        assert len(facts["payment.completed"]) == 1
        assert Transaction.objects.filter(credits_delta=0).count() == 1

    def test_a_zero_amount_zero_credit_invoice_is_not_a_payment(
        self, api_client, user, facts
    ):
        sub = _subscription(user, plan=HOST_PLAN)

        _post(api_client, _invoice_event(sub, seed="free-month", amount_paid=0))

        assert facts["payment.completed"] == []
        assert Transaction.objects.count() == 0

    def test_the_first_payment_of_a_zero_credit_plan_is_announced_once(
        self, api_client, user, facts
    ):
        checkout = _plan_checkout_event(user, plan=HOST_PLAN, amount_total=900, seed="start")
        _post(api_client, checkout)
        sub = Subscription.objects.get(user=user)
        first_invoice = _invoice_event(
            sub, seed="first:start", billing_reason="subscription_create", amount_paid=900
        )
        _post(api_client, first_invoice)

        [payload] = _payloads(facts["payment.completed"])
        assert payload["amount_cents"] == 900
        assert payload["billing_reason"] == "subscription_create"
        row = Transaction.objects.get(pk=payload["transaction_id"])
        assert row.credits_delta == 0

    def test_the_first_payment_of_a_credit_plan_is_still_announced_once(
        self, api_client, user, facts
    ):
        _post(api_client, _plan_checkout_event(user, plan="pro", amount_total=1500, seed="pro1"))
        sub = Subscription.objects.get(user=user)
        _post(api_client, _invoice_event(
            sub, seed="first:pro1", billing_reason="subscription_create"
        ))

        assert len(facts["payment.completed"]) == 1

    def test_the_receipt_subscriber_finds_the_row_it_is_keyed_on(
        self, api_client, user, facts, monkeypatch
    ):
        sent = []
        monkeypatch.setattr(
            "stapel_billing.notifications._send",
            lambda notification_type, **kw: sent.append((notification_type, kw)) or True,
        )
        sub = _subscription(user, plan=HOST_PLAN)

        _post(api_client, _invoice_event(sub, seed="receipt", amount_paid=900))

        assert len(sent) == 1
        assert sent[0][1]["user_id"] == str(user.id)
