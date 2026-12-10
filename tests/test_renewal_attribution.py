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
import os
import threading
from urllib.parse import parse_qsl, urlsplit

import pytest
from django.db import connections, transaction

from stapel_billing import services
from stapel_billing.catalog import CREDIT_PACKAGES_BY_SLUG
from stapel_billing.models import (
    ProviderGrant,
    StripeWebhookEvent,
    Transaction,
    TransactionType,
)
from stapel_billing.providers.base import ProviderRejected, ProviderUnavailable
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
        assert row.metadata["paid_by"] == {sid("pi", "older"): 1500, sid("ch", "older"): 1500}

    @pytest.mark.parametrize("failure", ["HTTP 500", "HTTP 429", "no connection"])
    def test_a_transient_lookup_failure_is_redelivered_not_dropped(
        self, api_client, user, facts, kind, failure
    ):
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
        LookupProvider.failures = [ProviderUnavailable(f"invoice payments lookup: {failure}")]

        assert _post_raw(api_client, event).status_code == 500

        assert facts["payment.refunded"] == []
        assert not ProviderGrant.objects.filter(scope=ProviderGrant.SCOPE_REFUND_FACT).exists()
        stored = StripeWebhookEvent.objects.get(stripe_event_id=event["id"])
        assert stored.processed_at is None and stored.error

        assert _post_raw(api_client, event).status_code == 200
        assert _post_raw(api_client, event).status_code == 200

        assert len(facts["payment.refunded"]) == 1
        assert LookupProvider.lookups == [sid("pi", "flaky")] * 2

    def test_a_refused_lookup_is_answered_and_not_redelivered(
        self, api_client, user, facts, caplog, kind
    ):
        _renewal_row(api_client, user, seed="refused")
        LookupProvider.failures = [ProviderRejected("403", "invoice payments lookup: HTTP 403")]
        caplog.set_level(logging.WARNING, logger="stapel_billing.services")

        resp = _money_back(api_client, kind, seed="refused", amount=1500)

        assert resp.status_code == 200
        assert facts["payment.refunded"] == []
        refused = [r.getMessage() for r in caplog.records if "refused the lookup" in r.getMessage()]
        assert refused == [
            f"cannot tie payment {sid('pi', 'refused')} to an invoice: the provider "
            "refused the lookup (HTTP 403)"
        ]
        assert StripeWebhookEvent.objects.filter(processed_at__isnull=True).count() == 0

    def test_a_dispute_naming_only_the_charge_of_a_refunded_payment(
        self, api_client, user, facts, kind
    ):
        """A refund names the charge beside the payment intent; a dispute that
        names only the charge is then found by it. ``kind`` is the first
        money returned; the dispute follows it."""
        _sub, row = _renewal_row(api_client, user, seed="charge-only")
        _paid(api_client, invoice_id=sid("in", "renewal:charge-only"),
              payment_seed="charge-only", amount=1500)
        if kind == "refund":
            _post(api_client, _refund_event(seed="charge-only", amount=1500, refunded=500))
        else:
            _post(api_client, _dispute_event(
                seed="charge-only", status="lost", amount=500, event_type="charge.dispute.closed",
            ))

        row.refresh_from_db()
        assert row.metadata["paid_by"][sid("ch", "charge-only")] == 1500
        event = _dispute_event(seed="charge-only", status="lost", amount=1000, payment_intent=None)
        event["id"] = sid("evt", f"charge-only-dispute:{kind}")
        event["data"]["object"]["id"] = sid("du", f"charge-only:{kind}")
        _post(api_client, event)

        assert len(facts["payment.refunded"]) == 2
        last = _payloads(facts["payment.refunded"])[-1]
        assert last["transaction_id"] == str(row.id)
        assert last["dispute_id"] == sid("du", f"charge-only:{kind}")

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


class _Wire:
    """The SDK's lowest seam: an ``HTTPClient`` whose ``request`` answers
    from a script and records what was sent."""

    def __init__(self, stripe, answers):
        recorder = self
        self.sent = []
        self.built = []
        self.answers = list(answers)

        class Recorder(stripe.HTTPClient):
            name = "recorder"

            def __init__(self, *args, **kwargs):
                recorder.built.append(kwargs)
                super().__init__(**{k: kwargs[k] for k in ("verify_ssl_certs", "proxy") if k in kwargs})

            def request(self, method, url, headers, post_data=None, **_):
                recorder.sent.append((method, url, dict(headers)))
                answer = recorder.answers.pop(0)
                if isinstance(answer, Exception):
                    raise answer
                status, body = answer
                return json.dumps(body), status, {}

            def close(self):
                return None

        self.client_class = Recorder


def _listing(*entries, has_more=False):
    return {"object": "list", "data": list(entries), "has_more": has_more,
            "url": "/v1/invoice_payments"}


def _entry(seed):
    return stripe_payloads.invoice_payment(
        invoice_id=sid("in", seed), payment_intent=sid("pi", "sdk"), amount_paid=1500, seed=seed,
    )


@pytest.fixture
def stripe_wire(monkeypatch):
    stripe = pytest.importorskip("stripe")
    from stapel_billing.providers.stripe import StripeProvider

    monkeypatch.setattr(StripeProvider, "api_key", property(lambda self: "sk_test_lookup"))
    monkeypatch.setattr(stripe, "default_http_client", None)
    monkeypatch.setattr(stripe, "api_base", "https://stripe-gateway.example")
    monkeypatch.setattr(stripe, "proxy", "http://proxy.example:3128")

    def wire(*answers):
        installed = _Wire(stripe, answers)
        monkeypatch.setattr(stripe, "RequestsClient", installed.client_class)
        return installed

    wire.stripe = stripe
    wire.provider = StripeProvider()
    return wire


class TestStripeInvoicePaymentLookup:
    """Runs against whatever stripe SDK is installed: it fails, rather than
    skips, when that SDK cannot make the lookup."""

    def test_the_request_and_its_client(self, stripe_wire):
        wire = stripe_wire((200, _listing(_entry("sdk"))))

        listed = stripe_wire.provider.fetch_invoice_payments(payment_intent=sid("pi", "sdk"))

        assert listed == [_entry("sdk")]
        [(method, url, headers)] = wire.sent
        assert method == "get"
        parts = urlsplit(url)
        assert (parts.scheme, parts.netloc, parts.path) == (
            "https", "stripe-gateway.example", "/v1/invoice_payments"
        )
        assert parse_qsl(parts.query) == [
            ("payment[type]", "payment_intent"),
            ("payment[payment_intent]", sid("pi", "sdk")),
            ("limit", "100"),
        ]
        assert headers["Stripe-Version"] == "2025-03-31.basil"
        assert headers["Authorization"] == "Bearer sk_test_lookup"
        [built] = wire.built
        assert built["timeout"] == 4
        assert built["proxy"] == "http://proxy.example:3128"

    def test_pages_are_followed(self, stripe_wire):
        wire = stripe_wire(
            (200, _listing(_entry("p1"), has_more=True)),
            (200, _listing(_entry("p2"))),
        )

        listed = stripe_wire.provider.fetch_invoice_payments(payment_intent=sid("pi", "sdk"))

        assert [e["invoice"] for e in listed] == [sid("in", "p1"), sid("in", "p2")]
        second = dict(parse_qsl(urlsplit(wire.sent[1][1]).query))
        assert second["starting_after"] == _entry("p1")["id"]

    def test_the_hosts_own_client_is_used_when_set(self, stripe_wire, monkeypatch):
        wire = stripe_wire((200, _listing()))
        own = wire.client_class()
        wire.built.clear()
        monkeypatch.setattr(stripe_wire.stripe, "default_http_client", own)

        assert stripe_wire.provider.fetch_invoice_payments(payment_intent=sid("pi", "sdk")) == []
        assert wire.built == [] and len(wire.sent) == 1

    @pytest.mark.parametrize("status", [400, 401, 403, 404])
    def test_a_refusal_is_permanent(self, stripe_wire, status):
        stripe_wire((status, {"error": {"message": "secret detail"}}))

        with pytest.raises(ProviderRejected) as caught:
            stripe_wire.provider.fetch_invoice_payments(payment_intent=sid("pi", "sdk"))
        assert caught.value.code == str(status)
        assert "secret detail" not in str(caught.value)

    @pytest.mark.parametrize("status", [429, 500, 503])
    def test_a_busy_or_broken_provider_is_transient(self, stripe_wire, monkeypatch, status):
        stripe_wire((status, {}), (status, {}))
        monkeypatch.setattr(
            stripe_wire.stripe.HTTPClient, "_sleep_time_seconds", lambda *a, **k: 0
        )

        with pytest.raises(ProviderUnavailable):
            stripe_wire.provider.fetch_invoice_payments(payment_intent=sid("pi", "sdk"))

    def test_no_connection_is_transient(self, stripe_wire, monkeypatch):
        error = stripe_wire.stripe.APIConnectionError("unreachable")
        stripe_wire(error, error)
        monkeypatch.setattr(
            stripe_wire.stripe.HTTPClient, "_sleep_time_seconds", lambda *a, **k: 0
        )

        with pytest.raises(ProviderUnavailable):
            stripe_wire.provider.fetch_invoice_payments(payment_intent=sid("pi", "sdk"))

    def test_the_mock_provider_knows_no_invoices(self):
        assert MockProvider().fetch_invoice_payments(payment_intent=sid("pi", "mock")) == []


needs_postgres = pytest.mark.skipif(
    not os.environ.get("STAPEL_TEST_DATABASE_URL"),
    reason="needs a real Postgres: set STAPEL_TEST_DATABASE_URL",
)


@needs_postgres
@pytest.mark.django_db(transaction=True)
def test_a_payment_handled_while_its_invoice_row_is_uncommitted_still_lands(user):
    """The invoice's row is written but not committed when the payment event
    is handled: the payment finds no row, and the row read the stored events
    before that event existed. The read after commit closes the window."""
    sub = _subscription(user, plan="pro", seed="window")
    invoice_id = sid("in", "renewal:window")
    payment = _invoice_payment_event(
        invoice_id=invoice_id, payment_intent=sid("pi", "window"), amount_paid=1500, seed="window",
    )
    row_written = threading.Event()
    payment_handled = threading.Event()
    errors = []

    def invoice_side():
        try:
            with transaction.atomic():
                services.handle_invoice_paid(_invoice_event(sub, seed="renewal:window"))
                row_written.set()
                assert payment_handled.wait(20)
        except Exception as exc:  # noqa: BLE001 — asserted below
            errors.append(exc)
        finally:
            row_written.set()
            connections.close_all()

    def payment_side():
        try:
            assert row_written.wait(20)
            StripeWebhookEvent.objects.create(
                stripe_event_id=payment["id"], event_type=payment["type"], payload=payment,
            )
            services.handle_invoice_payment_paid(payment)
            assert not Transaction.objects.filter(metadata__stripe_invoice_id=invoice_id).exists()
        except Exception as exc:  # noqa: BLE001 — asserted below
            errors.append(exc)
        finally:
            payment_handled.set()
            connections.close_all()

    threads = [threading.Thread(target=invoice_side), threading.Thread(target=payment_side)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert not any(t.is_alive() for t in threads), "a side hung"
    assert not errors, errors

    row = Transaction.objects.get(metadata__stripe_invoice_id=invoice_id)
    assert row.metadata["paid_by"] == {sid("pi", "window"): 1500}
