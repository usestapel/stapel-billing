"""Which payment a refund or a dispute returns money from.

On provider API versions from 2025-03-31 an invoice's events do not name the
payment that paid it, and a charge or a dispute does not name its invoice.
The one link is ``invoice_payment.paid``: its payment intent is stamped on
the invoice's ledger row under ``paid_by``. A payment no row is tied to is
looked up at the provider once, when its refund or dispute arrives. Every
payload here has the provider's default shape (``stripe_payloads``).

The clawback does not read ``paid_by``: whether a refunded renewal gives its
credits back is not decided here.
"""

import json
import logging

import pytest

from stapel_billing import services
from stapel_billing.catalog import CREDIT_PACKAGES_BY_SLUG
from stapel_billing.models import (
    ProviderGrant,
    StripeWebhookEvent,
    Transaction,
    TransactionType,
)
from stapel_billing.providers.mock import MockProvider

from . import money_events, stripe_payloads
from .money_events import (
    LookupProvider,
    _dispute_event,
    _invoice_event,
    _invoice_payment_event,
    _payloads,
    _plan_checkout_event,
    _post,
    _refund_event,
    _subscription,
    sid,
)
from .test_webhooks import WEBHOOK_URL

_json_provider = pytest.fixture(autouse=True)(money_events.json_provider)
facts = pytest.fixture(money_events.record_facts)

KINDS = ["refund", "dispute"]


def _post_raw(client, event):
    return client.post(
        WEBHOOK_URL,
        data=json.dumps(event),
        content_type="application/json",
        HTTP_STRIPE_SIGNATURE="good",
    )


def _paid(client, *, invoice_id, payment_seed, amount):
    _post(client, _invoice_payment_event(
        invoice_id=invoice_id,
        payment_intent=sid("pi", payment_seed),
        amount_paid=amount,
        seed=payment_seed,
    ))


def _renewal_row(client, user, *, seed, amount=1500):
    sub = _subscription(user, plan="pro", seed=seed)
    _post(client, _invoice_event(sub, seed=f"renewal:{seed}", amount_paid=amount))
    return sub, Transaction.objects.get(metadata__stripe_invoice_id=sid("in", f"renewal:{seed}"))


def _money_back(client, kind, *, seed, amount):
    """A full refund, or a dispute that opens and is lost, of charge ``seed``."""
    if kind == "refund":
        return _post(client, _refund_event(seed=seed, amount=amount, refunded=amount))
    _post(client, _dispute_event(
        seed=seed, status="needs_response", event_type="charge.dispute.created", amount=amount,
    ))
    return _post(client, _dispute_event(seed=seed, status="lost", amount=amount))


def _balance(user):
    wallet = services.get_or_create_wallet(user)
    wallet.refresh_from_db()
    return wallet.balance


@pytest.mark.django_db
@pytest.mark.parametrize("kind", KINDS)
class TestEveryPaymentWeSoldIsAttributed:
    def test_a_renewal(self, api_client, user, facts, kind):
        _sub, row = _renewal_row(api_client, user, seed="renewal")
        _paid(api_client, invoice_id=sid("in", "renewal:renewal"), payment_seed="renewal",
              amount=1500)

        _money_back(api_client, kind, seed="renewal", amount=1500)

        [payload] = _payloads(facts["payment.refunded"])
        assert payload["refund_kind"] == kind
        assert payload["transaction_id"] == str(row.id)
        assert payload["plan"] == "pro"
        assert payload["invoice_id"] == sid("in", "renewal:renewal")
        assert payload["refund_amount_minor"] == 1500
        assert payload["full"] is True
        assert LookupProvider.lookups == []

    def test_a_renewal_whose_payment_event_came_first(self, api_client, user, facts, kind):
        _paid(api_client, invoice_id=sid("in", "renewal:early"), payment_seed="early",
              amount=1500)
        _sub, row = _renewal_row(api_client, user, seed="early")

        _money_back(api_client, kind, seed="early", amount=1500)

        [payload] = _payloads(facts["payment.refunded"])
        assert payload["transaction_id"] == str(row.id)
        assert LookupProvider.lookups == []

    def test_the_first_payment_of_a_subscription_bought_at_checkout(
        self, api_client, user, facts, kind
    ):
        _post(api_client, _plan_checkout_event(user, plan="pro", amount_total=1500, seed="first"))
        _paid(api_client, invoice_id=sid("in", "first:first"), payment_seed="first", amount=1500)
        row = Transaction.objects.get(metadata__stripe_session_id=sid("cs", "first"))

        _money_back(api_client, kind, seed="first", amount=1500)

        [payload] = _payloads(facts["payment.refunded"])
        assert payload["transaction_id"] == str(row.id)
        assert payload["plan"] == "pro"
        assert payload["invoice_id"] == sid("in", "first:first")
        assert LookupProvider.lookups == []

    def test_a_credit_package_bought_at_checkout(self, api_client, user, facts, kind):
        package = CREDIT_PACKAGES_BY_SLUG["starter"]
        session = stripe_payloads.checkout_session(
            session_id=sid("cs", "package"),
            mode="payment",
            amount_total=package.price_cents,
            currency=package.currency.lower(),
            customer=sid("cus", "package"),
            client_reference_id=str(user.id),
            metadata={"user_id": str(user.id), "package": "starter"},
            payment_intent=sid("pi", "package"),
        )
        _post(api_client, stripe_payloads.event(
            "checkout.session.completed", session, seed="checkout:package"
        ))
        row = Transaction.objects.get(metadata__stripe_session_id=sid("cs", "package"))

        _money_back(api_client, kind, seed="package", amount=package.price_cents)

        [payload] = _payloads(facts["payment.refunded"])
        assert payload["transaction_id"] == str(row.id)
        assert payload["package"] == "starter"
        assert LookupProvider.lookups == []

    def test_an_invoice_paid_in_two_partial_payments(self, api_client, user, facts, kind):
        _sub, row = _renewal_row(api_client, user, seed="split", amount=1500)
        invoice_id = sid("in", "renewal:split")
        _paid(api_client, invoice_id=invoice_id, payment_seed="split-a", amount=1000)
        _paid(api_client, invoice_id=invoice_id, payment_seed="split-b", amount=500)

        row.refresh_from_db()
        assert row.metadata["paid_by"] == {sid("pi", "split-a"): 1000, sid("pi", "split-b"): 500}

        _money_back(api_client, kind, seed="split-b", amount=500)

        [payload] = _payloads(facts["payment.refunded"])
        assert payload["transaction_id"] == str(row.id)
        assert payload["payment_intent_id"] == sid("pi", "split-b")
        assert payload["refund_amount_minor"] == 500
        assert LookupProvider.lookups == []

    def test_a_renewal_recorded_before_the_link_existed_is_looked_up(
        self, api_client, user, facts, kind
    ):
        _sub, row = _renewal_row(api_client, user, seed="older")
        assert "paid_by" not in row.metadata
        LookupProvider.invoice_payments = {
            sid("pi", "older"): [stripe_payloads.invoice_payment(
                invoice_id=sid("in", "renewal:older"),
                payment_intent=sid("pi", "older"),
                amount_paid=1500,
                seed="older",
            )],
        }

        _money_back(api_client, kind, seed="older", amount=1500)

        [payload] = _payloads(facts["payment.refunded"])
        assert payload["transaction_id"] == str(row.id)
        assert LookupProvider.lookups == [sid("pi", "older")]
        row.refresh_from_db()
        assert row.metadata["paid_by"] == {sid("pi", "older"): 1500}

    def test_a_failed_lookup_is_redelivered_not_dropped(self, api_client, user, facts, kind):
        _renewal_row(api_client, user, seed="flaky")
        LookupProvider.invoice_payments = {
            sid("pi", "flaky"): [stripe_payloads.invoice_payment(
                invoice_id=sid("in", "renewal:flaky"),
                payment_intent=sid("pi", "flaky"),
                amount_paid=1500,
                seed="flaky",
            )],
        }
        if kind == "refund":
            event = _refund_event(seed="flaky", amount=1500, refunded=1500)
        else:
            _post(api_client, _dispute_event(
                seed="flaky", status="needs_response",
                event_type="charge.dispute.created", amount=1500,
            ))
            event = _dispute_event(seed="flaky", status="lost", amount=1500)
        LookupProvider.failures = 1

        assert _post_raw(api_client, event).status_code == 500

        assert facts["payment.refunded"] == []
        assert not ProviderGrant.objects.filter(scope=ProviderGrant.SCOPE_REFUND_FACT).exists()
        stored = StripeWebhookEvent.objects.get(stripe_event_id=event["id"])
        assert stored.processed_at is None and stored.error

        assert _post_raw(api_client, event).status_code == 200
        assert _post_raw(api_client, event).status_code == 200

        assert len(facts["payment.refunded"]) == 1
        assert LookupProvider.lookups == [sid("pi", "flaky")] * 2

    def test_a_foreign_charge_of_a_known_customer_is_not_announced(
        self, api_client, user, facts, caplog, kind
    ):
        sub = _subscription(user, plan="pro", seed="foreign")
        caplog.set_level(logging.WARNING, logger="stapel_billing.services")

        if kind == "refund":
            _post(api_client, _refund_event(
                seed="foreign", amount=4900, refunded=4900, customer=sub.stripe_customer_id,
            ))
        else:
            _money_back(api_client, kind, seed="foreign", amount=4900)

        assert facts["payment.refunded"] == []
        assert sum("cannot attribute" in r.getMessage() for r in caplog.records) == 1
        assert LookupProvider.lookups == [sid("pi", "foreign")]


@pytest.mark.django_db
class TestTheClawbackIsUnchanged:
    def test_a_renewal_refund_is_announced_and_its_credits_stay(self, api_client, user, facts):
        """Characterisation: a renewal's charge names no invoice, so nothing
        is clawed back; ``paid_by`` ties the fact, not the clawback."""
        _sub, row = _renewal_row(api_client, user, seed="kept")
        _paid(api_client, invoice_id=sid("in", "renewal:kept"), payment_seed="kept", amount=1500)
        assert _balance(user) == 300

        _post(api_client, _refund_event(seed="kept", amount=1500, refunded=1500))

        assert _balance(user) == 300
        assert not Transaction.objects.filter(type=TransactionType.REFUND).exists()
        [payload] = _payloads(facts["payment.refunded"])
        assert payload["transaction_id"] == str(row.id)

    def test_paid_by_is_not_a_clawback_key(self, api_client, user):
        _sub, row = _renewal_row(api_client, user, seed="keys")
        _paid(api_client, invoice_id=sid("in", "renewal:keys"), payment_seed="keys", amount=1500)

        named = {"object": "charge", "id": sid("ch", "keys"), "payment_intent": sid("pi", "keys")}
        assert services._grant_transactions(named) == []
        assert [t.id for t in services._payment_transactions(named)] == [row.id]

    def test_an_older_api_charge_still_finds_its_renewal_by_invoice(
        self, api_client, user, facts
    ):
        """API versions before 2025-03-31 name the invoice on the charge."""
        _sub, row = _renewal_row(api_client, user, seed="named")

        _post(api_client, _refund_event(
            seed="named", amount=1500, refunded=1500, invoice=sid("in", "renewal:named"),
        ))

        [payload] = _payloads(facts["payment.refunded"])
        assert payload["transaction_id"] == str(row.id)
        assert LookupProvider.lookups == []


class TestProviderLookup:
    def test_stripe_lists_invoice_payments_by_payment_intent(self, settings, monkeypatch):
        stripe = pytest.importorskip("stripe")
        from stapel_billing.providers.stripe import StripeProvider

        seen = []
        answer = {"object": "list", "data": [stripe_payloads.invoice_payment(
            invoice_id=sid("in", "sdk"), payment_intent=sid("pi", "sdk"),
            amount_paid=1500, seed="sdk",
        )], "has_more": False, "url": "/v1/invoice_payments"}

        class Recorder(stripe.HTTPClient):
            name = "recorder"

            def request(self, method, url, headers, post_data=None):
                seen.append((method, url, headers.get("Stripe-Version")))
                return json.dumps(answer), 200, {}

        real = stripe.StripeClient
        monkeypatch.setattr(
            stripe, "StripeClient", lambda key: real(key, http_client=Recorder())
        )
        monkeypatch.setattr(StripeProvider, "api_key", property(lambda self: "sk_test_lookup"))

        listed = StripeProvider().fetch_invoice_payments(payment_intent=sid("pi", "sdk"))

        assert listed == answer["data"]
        [(method, url, version)] = seen
        assert method == "get"
        assert url == (
            "https://api.stripe.com/v1/invoice_payments?payment[type]=payment_intent"
            f"&payment[payment_intent]={sid('pi', 'sdk')}&limit=100"
        )
        assert version == "2025-03-31.basil"

    def test_the_mock_provider_knows_no_invoices(self):
        assert MockProvider().fetch_invoice_payments(payment_intent=sid("pi", "mock")) == []
