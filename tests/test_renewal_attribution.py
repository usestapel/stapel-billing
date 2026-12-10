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

import io
import json
import logging
import os
import threading
import time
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
    """The lowest seam both the SDK and the lookup reach: ``requests.Session.request``.

    Answers from a script and records each request's URL, headers and
    timeout. An answer is ``(status, body)``, ``(status, body, headers,
    delay)``, or an exception to raise; a delay past the read timeout times
    out, as requests does.
    """

    def __init__(self, answers):
        self.sent = []
        self.answers = list(answers)

    def request(self, session, method, url, **kwargs):
        import requests

        self.sent.append({"method": method.lower(), "url": url, **kwargs})
        session.cookies.set("tracker", "seen-before")
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, _Drip):
            response = requests.Response()
            response.status_code = 200
            response.raw = answer
            response.url = url
            return response
        status, body, headers, delay = (tuple(answer) + ({}, 0))[:4]
        timeout = kwargs.get("timeout")
        read = timeout[1] if isinstance(timeout, tuple) else timeout
        if delay and read is not None and delay > read:
            time.sleep(read)
            raise requests.ReadTimeout("read timed out")
        if delay:
            time.sleep(delay)
        response = requests.Response()
        response.status_code = status
        response._content = body if isinstance(body, bytes) else json.dumps(body).encode()
        response._content_consumed = True
        response.raw = io.BytesIO(b"")
        response.headers.update(headers)
        response.url = url
        return response


class _Drip:
    """A body that arrives one small chunk at a time, each in time for the
    read timeout, for as long as anyone reads."""

    def __init__(self, delay):
        self.delay = delay

    def stream(self, chunk_size, decode_content=True):
        yield b'{"object": "list", "data": ['
        while True:
            time.sleep(self.delay)
            yield b" "

    def close(self):
        return None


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
    requests = pytest.importorskip("requests")
    from stapel_billing.providers.stripe import StripeProvider

    monkeypatch.setattr(StripeProvider, "api_key", property(lambda self: "sk_test_lookup"))
    monkeypatch.setattr(StripeProvider, "_lookup_session_cache", None)
    monkeypatch.setattr(stripe, "api_key", "sk_test_lookup")
    monkeypatch.setattr(stripe, "default_http_client", None)
    monkeypatch.setattr(stripe, "api_base", "https://stripe-gateway.example")
    monkeypatch.setattr(stripe, "proxy", "http://proxy.example:3128")

    def wire(*answers):
        installed = _Wire(answers)
        monkeypatch.setattr(
            requests.Session, "request",
            lambda session, method, url, **kw: installed.request(session, method, url, **kw),
        )
        return installed

    wire.stripe = stripe
    wire.provider = StripeProvider()
    return wire


def _lookup(stripe_wire):
    return stripe_wire.provider.fetch_invoice_payments(payment_intent=sid("pi", "sdk"))


class TestStripeInvoicePaymentLookup:
    """Runs against whatever stripe SDK is installed: it fails, rather than
    skips, when that SDK cannot make the lookup."""

    def test_the_request(self, stripe_wire):
        wire = stripe_wire((200, _listing(_entry("sdk"))))

        assert _lookup(stripe_wire) == [_entry("sdk")]

        [sent] = wire.sent
        assert sent["method"] == "get"
        parts = urlsplit(sent["url"])
        assert (parts.scheme, parts.netloc, parts.path) == (
            "https", "stripe-gateway.example", "/v1/invoice_payments"
        )
        assert parse_qsl(parts.query) == [
            ("payment[type]", "payment_intent"),
            ("payment[payment_intent]", sid("pi", "sdk")),
            ("limit", "100"),
        ]
        assert sent["headers"]["Stripe-Version"] == "2025-03-31.basil"
        assert sent["headers"]["Authorization"] == "Bearer sk_test_lookup"
        assert sent["proxies"] == {
            "http": "http://proxy.example:3128", "https": "http://proxy.example:3128"
        }
        assert sent["allow_redirects"] is False

    def test_the_short_timeout_holds_after_the_sdk_built_its_own_client(self, stripe_wire):
        wire = stripe_wire(
            (200, {"id": sid("cus", "sdk"), "object": "customer"}),
            (200, _listing()),
        )
        stripe_wire.stripe.Customer.retrieve(sid("cus", "sdk"))
        assert stripe_wire.stripe.default_http_client is not None
        assert wire.sent[0]["timeout"] == 80

        _lookup(stripe_wire)

        connect, read = wire.sent[1]["timeout"]
        assert connect <= 2.0
        assert read <= stripe_wire.provider.INVOICE_PAYMENTS_DEADLINE_SECONDS

    def test_the_sdk_client_only_by_opt_in(self, stripe_wire, settings):
        settings.STAPEL_BILLING = {
            **getattr(settings, "STAPEL_BILLING", {}),
            "STRIPE_LOOKUP_USES_SDK_HTTP_CLIENT": True,
        }
        from stapel_billing.conf import billing_settings

        billing_settings.reload()
        try:
            wire = stripe_wire((200, _listing()))
            stripe_wire.stripe.default_http_client = stripe_wire.stripe.RequestsClient(timeout=30)

            assert _lookup(stripe_wire) == []
            assert wire.sent[0]["timeout"] == 30
        finally:
            settings.STAPEL_BILLING = {
                k: v for k, v in settings.STAPEL_BILLING.items()
                if k != "STRIPE_LOOKUP_USES_SDK_HTTP_CLIENT"
            }
            billing_settings.reload()

    def test_pages_are_followed(self, stripe_wire):
        wire = stripe_wire(
            (200, _listing(_entry("p1"), has_more=True)),
            (200, _listing(_entry("p2"))),
        )

        assert [e["invoice"] for e in _lookup(stripe_wire)] == [sid("in", "p1"), sid("in", "p2")]
        assert dict(parse_qsl(urlsplit(wire.sent[1]["url"]).query))["starting_after"] == (
            _entry("p1")["id"]
        )

    def test_has_more_without_an_id_stops(self, stripe_wire):
        nameless = {k: v for k, v in _entry("p1").items() if k != "id"}
        wire = stripe_wire((200, _listing(nameless, has_more=True)))

        assert _lookup(stripe_wire) == [nameless]
        assert len(wire.sent) == 1

    @pytest.mark.parametrize("status", [400, 403, 404])
    def test_a_refusal_is_permanent(self, stripe_wire, status):
        stripe_wire((status, {"error": {"message": "secret detail"}}))

        with pytest.raises(ProviderRejected) as caught:
            _lookup(stripe_wire)
        assert caught.value.code == str(status)
        assert "secret detail" not in str(caught.value)

    @pytest.mark.parametrize("status", [301, 401, 409, 429, 500, 503])
    def test_a_busy_broken_or_unauthorised_provider_is_transient(self, stripe_wire, status):
        stripe_wire((status, {}))

        with pytest.raises(ProviderUnavailable):
            _lookup(stripe_wire)

    @pytest.mark.parametrize("body", [b"<html>gateway</html>", b"[1, 2]", b"null"])
    def test_an_answer_that_is_not_a_json_object_is_transient(self, stripe_wire, body):
        stripe_wire((200, body))

        with pytest.raises(ProviderUnavailable):
            _lookup(stripe_wire)

    def test_no_connection_is_transient(self, stripe_wire):
        import requests

        stripe_wire(requests.ConnectionError("unreachable"))

        with pytest.raises(ProviderUnavailable) as caught:
            _lookup(stripe_wire)
        assert "unreachable" not in str(caught.value)

    def test_retry_after_is_never_slept_on(self, stripe_wire):
        wire = stripe_wire((503, {}, {"Retry-After": "60"}, 0), (200, _listing()))

        started = time.monotonic()
        with pytest.raises(ProviderUnavailable):
            _lookup(stripe_wire)
        assert time.monotonic() - started < 1
        assert len(wire.sent) == 1

    def test_slow_pages_stop_at_the_deadline(self, stripe_wire, monkeypatch):
        from stapel_billing.providers.stripe import StripeProvider

        monkeypatch.setattr(StripeProvider, "INVOICE_PAYMENTS_DEADLINE_SECONDS", 1.0)
        page = (200, _listing(_entry("slow"), has_more=True), {}, 0.4)
        wire = stripe_wire(*[page] * 5)

        started = time.monotonic()
        with pytest.raises(ProviderUnavailable):
            _lookup(stripe_wire)
        assert time.monotonic() - started < 1.0
        assert 2 <= len(wire.sent) < 5
        assert all(sent["timeout"][1] <= 1.0 for sent in wire.sent)

    def test_a_dripping_answer_stops_at_the_deadline(self, stripe_wire, monkeypatch):
        from stapel_billing.providers.stripe import StripeProvider

        monkeypatch.setattr(StripeProvider, "INVOICE_PAYMENTS_DEADLINE_SECONDS", 1.0)
        stripe_wire(_Drip(0.05))

        started = time.monotonic()
        with pytest.raises(ProviderUnavailable, match="out of time"):
            _lookup(stripe_wire)
        assert time.monotonic() - started < 1.2

    def test_an_oversized_answer_is_transient(self, stripe_wire, monkeypatch):
        from stapel_billing.providers.stripe import StripeProvider

        monkeypatch.setattr(StripeProvider, "INVOICE_PAYMENTS_MAX_BODY_BYTES", 100)
        stripe_wire((200, _listing(*[_entry(f"big{i}") for i in range(3)])))

        with pytest.raises(ProviderUnavailable, match="too large"):
            _lookup(stripe_wire)

    def test_the_session_keeps_no_cookies(self, stripe_wire):
        stripe_wire((200, _listing(_entry("c1"), has_more=True)), (200, _listing()))

        _lookup(stripe_wire)

        from stapel_billing.providers.stripe import StripeProvider

        session = StripeProvider._lookup_session_cache
        assert len(session.cookies) == 0
        assert list(session.cookies.get_policy().allowed_domains()) == []

    def test_the_mock_provider_knows_no_invoices(self):
        assert MockProvider().fetch_invoice_payments(payment_intent=sid("pi", "mock")) == []


class _Server:
    """A loopback HTTP server that plays one script per connection.

    A script is a list of ``(bytes, delay)`` steps sent in order on one
    connection, after one request has been read before each answer. A
    "drip" step sends its bytes one at a time, ``delay`` apart, and gives up
    after ``_Server.DRIP_LIMIT`` seconds so a test of broken code still ends.
    """

    DRIP_LIMIT = 6.0

    def __init__(self, *answers):
        import socket

        self.answers = list(answers)
        self.requests = []
        self.connections = 0
        self.listener = socket.socket()
        self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(4)
        self.listener.settimeout(0.2)
        self.port = self.listener.getsockname()[1]
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        while not self.stopped.is_set() and self.answers:
            try:
                conn, _ = self.listener.accept()
            except OSError:
                continue
            self.connections += 1
            with conn:
                conn.settimeout(self.DRIP_LIMIT)
                try:
                    while self.answers and not self.stopped.is_set():
                        request = conn.recv(65536)
                        if not request:
                            break
                        self.requests.append(request)
                        self._answer(conn, self.answers.pop(0))
                except OSError:
                    pass

    def _answer(self, conn, answer):
        if isinstance(answer, dict):
            body = json.dumps(answer).encode()
            conn.sendall(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                + f"Content-Length: {len(body)}\r\n\r\n".encode() + body
            )
            return
        head, drip, delay = answer
        conn.sendall(head)
        started = time.monotonic()
        for byte in drip:
            if self.stopped.is_set() or time.monotonic() - started > self.DRIP_LIMIT:
                return
            time.sleep(delay)
            conn.sendall(bytes([byte]))

    def stop(self):
        self.stopped.set()
        self.listener.close()
        self.thread.join(timeout=self.DRIP_LIMIT + 1)


@pytest.fixture
def loopback_stripe(monkeypatch):
    """The real lookup session, adapter and sockets, against ``_Server``."""
    stripe = pytest.importorskip("stripe")
    pytest.importorskip("requests")
    from stapel_billing.providers.stripe import StripeProvider

    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(StripeProvider, "api_key", property(lambda self: "sk_test_lookup"))
    monkeypatch.setattr(StripeProvider, "_lookup_session_cache", None)
    monkeypatch.setattr(StripeProvider, "INVOICE_PAYMENTS_DEADLINE_SECONDS", 1.0)
    monkeypatch.setattr(stripe, "api_key", "sk_test_lookup")
    monkeypatch.setattr(stripe, "default_http_client", None)
    monkeypatch.setattr(stripe, "proxy", None)
    servers = []

    def serve(*answers):
        server = _Server(*answers)
        servers.append(server)
        monkeypatch.setattr(stripe, "api_base", f"http://127.0.0.1:{server.port}")
        return server

    yield serve
    for server in servers:
        server.stop()


_SLOW_HEAD = (
    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
    b"Content-Length: 100000\r\n\r\n" b'{"object": "list", "data": ['
)


class TestStripeInvoicePaymentLookupOnSockets:
    """The deadline against a real socket: a server may feed every read just
    in time for the socket timeout, byte by byte, inside one chunk."""

    def _timed_lookup(self):
        from stapel_billing.providers.stripe import StripeProvider

        started = time.monotonic()
        with pytest.raises(ProviderUnavailable, match="out of time"):
            StripeProvider().fetch_invoice_payments(payment_intent=sid("pi", "sdk"))
        return time.monotonic() - started

    def test_a_body_fed_byte_by_byte_stops_at_the_deadline(self, loopback_stripe):
        loopback_stripe((_SLOW_HEAD, b" " * 1000, 0.1))

        assert self._timed_lookup() < 1.5

    def test_headers_fed_byte_by_byte_stop_at_the_deadline(self, loopback_stripe):
        loopback_stripe((b"", _SLOW_HEAD, 0.1))

        assert self._timed_lookup() < 1.5

    def test_pages_on_one_connection(self, loopback_stripe):
        from stapel_billing.providers.stripe import StripeProvider

        server = loopback_stripe(
            _listing(_entry("p1"), has_more=True), _listing(_entry("p2"))
        )

        found = StripeProvider().fetch_invoice_payments(payment_intent=sid("pi", "sdk"))

        assert [e["invoice"] for e in found] == [sid("in", "p1"), sid("in", "p2")]
        assert server.connections == 1
        first = server.requests[0].decode()
        assert first.startswith("GET /v1/invoice_payments?")
        assert "Authorization: Bearer sk_test_lookup" in first

    def test_a_finished_lookup_leaves_the_connection_open(self, loopback_stripe):
        from stapel_billing.providers.stripe import StripeProvider

        server = loopback_stripe(_listing(), _listing())

        provider = StripeProvider()
        assert provider.fetch_invoice_payments(payment_intent=sid("pi", "sdk")) == []
        time.sleep(1.2)
        assert provider.fetch_invoice_payments(payment_intent=sid("pi", "sdk")) == []
        assert server.connections == 1


@pytest.mark.django_db
def test_no_lookup_inside_a_host_transaction(api_client, user, facts, caplog):
    """With ATOMIC_REQUESTS the delivery runs inside a transaction; the
    provider is not called from there."""
    from django.db import transaction as db_transaction

    _renewal_row(api_client, user, seed="atomic")
    LookupProvider.invoice_payments = {sid("pi", "atomic"): [stripe_payloads.invoice_payment(
        invoice_id=sid("in", "renewal:atomic"), payment_intent=sid("pi", "atomic"),
        amount_paid=1500, seed="atomic",
    )]}
    caplog.set_level(logging.WARNING, logger="stapel_billing.services")
    event = _refund_event(seed="atomic", amount=1500, refunded=1500)
    log = StripeWebhookEvent.objects.create(
        stripe_event_id=event["id"], event_type=event["type"], payload=event,
    )

    with db_transaction.atomic():
        services.apply_stored_event(log, event)

    assert LookupProvider.lookups == []
    assert facts["payment.refunded"] == []
    assert sum("inside a transaction" in r.getMessage() for r in caplog.records) == 1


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


@pytest.mark.django_db
def test_the_lookup_runs_when_the_host_wraps_requests_in_transactions(
    api_client, user, facts, monkeypatch
):
    """``ATOMIC_REQUESTS = True``: the webhook view opts out, so the refund of
    a row with no recorded link is still looked up and announced."""
    from django.db import connections as db_connections

    monkeypatch.setitem(db_connections["default"].settings_dict, "ATOMIC_REQUESTS", True)
    _sub, row = _renewal_row(api_client, user, seed="atomic-requests")
    LookupProvider.invoice_payments = {sid("pi", "atomic-requests"): [stripe_payloads.invoice_payment(
        invoice_id=sid("in", "renewal:atomic-requests"), payment_intent=sid("pi", "atomic-requests"),
        amount_paid=1500, seed="atomic-requests",
    )]}

    _post(api_client, _refund_event(seed="atomic-requests", amount=1500, refunded=1500))

    assert LookupProvider.lookups == [sid("pi", "atomic-requests")]
    [payload] = _payloads(facts["payment.refunded"])
    assert payload["transaction_id"] == str(row.id)


@pytest.mark.django_db(transaction=True)
def test_autocommit_off_counts_as_a_transaction():
    assert services._inside_a_transaction() is False
    transaction.set_autocommit(False)
    try:
        assert services._inside_a_transaction() is True
    finally:
        transaction.rollback()
        transaction.set_autocommit(True)
    with transaction.atomic():
        assert services._inside_a_transaction() is True
