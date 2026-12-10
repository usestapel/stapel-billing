"""What a mid-period plan change invoice grants today (characterisation)."""

import pytest
from stapel_billing import services
from stapel_billing.models import Transaction, TransactionType

from . import money_events
from .money_events import (
    _invoice_event,
    _post,
    _subscription,
)

_json_provider = pytest.fixture(autouse=True)(money_events.json_provider)
facts = pytest.fixture(money_events.record_facts)


# ─── What a mid-period plan change invoice grants today ───────────────


@pytest.mark.django_db
class TestProrationInvoiceToday:
    def test_a_proration_invoice_grants_a_whole_monthly_bundle(
        self, api_client, user, facts
    ):
        """Characterisation, not a specification.

        An upgrade invoiced at once (``billing_reason = subscription_update``)
        charges a prorated difference, but the handler grants the plan's full
        monthly bundle again, on top of the bundle the period already got.
        The owner decides the fix; this pins what happens until then.
        """
        sub = _subscription(user, plan="pro", seed="prorate")
        _post(api_client, _invoice_event(sub, seed="prorate-cycle"))
        _post(api_client, _invoice_event(
            sub, seed="prorate-upgrade", billing_reason="subscription_update",
            amount_paid=317,
        ))

        grants = list(
            Transaction.objects.filter(type=TransactionType.SUBSCRIPTION_BONUS)
            .order_by("created_at")
            .values_list("credits_delta", "amount_cents")
        )
        assert grants == [(300, 1500), (300, 317)]
        wallet = services.get_or_create_wallet(user)
        wallet.refresh_from_db()
        assert wallet.balance == 600
