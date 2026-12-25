"""Stripe implementation of the PaymentProvider abstraction.

Keys are read lazily through ``billing_settings`` at call time
(STRIPE_SECRET_KEY / STRIPE_WEBHOOK_SECRET) — never frozen at import.

Without a key this provider **refuses**: every entry point raises
:class:`~stapel_billing.providers.base.ProviderNotConfiguredError`. The dev
placeholder URLs it used to return instead are a fabricated success — a 200
with a ``cs_dev_*`` session id, a "cancelled" subscription nobody cancelled —
and they are now reachable only when the deployment opts in explicitly with
``STAPEL_BILLING["ALLOW_UNCONFIGURED_PAYMENT_PROVIDER"]``, which is loud in
both the log and ``manage.py check`` (W104).
"""
from __future__ import annotations

import contextlib
import contextvars
import functools
import json
import logging
import operator
import socket
import threading
import time
from typing import Optional, Tuple
from urllib.parse import urlencode

from ..catalog import CREDIT_PACKAGES_BY_SLUG, get_plan
from .base import (
    NoProviderCustomerError,
    PaymentProvider,
    ProviderNotConfiguredError,
    ProviderRejected,
    ProviderUnavailable,
)

logger = logging.getLogger(__name__)


#: Stripe accepts ``expires_at`` between 30 minutes and 24 hours after the
#: session's creation; the margin keeps a value at either bound inside it
#: when the two clocks differ.
_EXPIRES_AT_MARGIN_SECONDS = 120
_EXPIRES_AT_MIN_SECONDS = 1800 + _EXPIRES_AT_MARGIN_SECONDS
_EXPIRES_AT_MAX_SECONDS = 86400 - _EXPIRES_AT_MARGIN_SECONDS

#: HTTP statuses of a Stripe error that are not an answer about the session:
#: a key without access, a conflicting idempotent request, a rate limit.
_NOT_A_REFUSAL = frozenset({401, 403, 409, 429})


def _refused(exc: BaseException) -> bool:
    """*exc* is the provider answering "no" about the request itself (4xx)."""
    status = getattr(exc, "http_status", None)
    return isinstance(status, int) and 400 <= status < 500 and status not in _NOT_A_REFUSAL


def _does_not_exist(exc: BaseException) -> bool:
    """*exc* is Stripe saying that the object does not exist for this key.

    Only the coded answer counts. A bare 404 is an unknown URL or a proxy, and
    a key of the wrong mode is told that a similar object exists in the other.
    """
    return (
        getattr(exc, "http_status", None) == 404
        and getattr(exc, "code", None) == "resource_missing"
        and "similar object exists" not in str(exc)
    )


#: Set inside :meth:`StripeProvider.bounded_calls`.
_bounded = contextvars.ContextVar("stapel_billing_stripe_bounded", default=False)

#: The SDK logs every request path, the HTTP clients under it too: the path,
#: and at DEBUG the body, hold provider ids.
_HTTP_LOGGERS = (
    "stripe",
    "urllib3.connectionpool", "urllib3.poolmanager", "urllib3.util.retry",
    "httpx", "httpcore.http11", "httpcore.http2",
)
_unlogged = contextvars.ContextVar("stapel_billing_stripe_unlogged", default=False)


def _is_logged(record: logging.LogRecord) -> bool:
    return not _unlogged.get()


@contextlib.contextmanager
def _no_http_log():
    """Drop what the SDK logs in this context; the host's own calls keep theirs."""
    for name in _HTTP_LOGGERS:
        logging.getLogger(name).addFilter(_is_logged)  # adding it again is a no-op
    token = _unlogged.set(True)
    try:
        yield
    finally:
        _unlogged.reset(token)


class StripeProvider(PaymentProvider):
    name = "stripe"
    checkout_session_options = True

    # ── lazy configuration ─────────────────────────────────

    @property
    def api_key(self) -> str:
        from ..conf import billing_settings

        return billing_settings.STRIPE_SECRET_KEY or ""

    @property
    def webhook_secret(self) -> str:
        from ..conf import billing_settings

        return billing_settings.STRIPE_WEBHOOK_SECRET or ""

    def _stripe_module(self):
        try:
            import stripe  # type: ignore
        except ImportError:
            return None
        if self.api_key:
            stripe.api_key = self.api_key
        return stripe

    def _configured_stripe(self):
        """Return the stripe module iff both the SDK and a key are present."""
        stripe = self._stripe_module()
        if not stripe or not self.api_key:
            return None
        return stripe

    def is_configured(self) -> bool:
        return self._configured_stripe() is not None

    def _refuse_unless_dev_placeholders_allowed(self, operation: str) -> None:
        """Raise unless the deployment asked for fake results explicitly.

        The placeholder exists so a developer can walk the flow without a
        Stripe account. In every other deployment "Stripe is not set up" must
        surface as a failure — a fabricated checkout URL, portal link or
        silent cancel is the service lying about money on the operator's
        behalf.
        """
        from ..conf import allow_unconfigured_payment_provider

        if not allow_unconfigured_payment_provider():
            raise ProviderNotConfiguredError(
                f"Stripe is not configured (STAPEL_BILLING['STRIPE_SECRET_KEY'] "
                f"is empty or the stripe SDK is missing), so {operation} cannot "
                "be served. Set the key, or opt into dev placeholders with "
                "STAPEL_BILLING['ALLOW_UNCONFIGURED_PAYMENT_PROVIDER']."
            )
        logger.warning(
            "Stripe is not configured — serving a dev placeholder for %s "
            "because ALLOW_UNCONFIGURED_PAYMENT_PROVIDER is on. No payment "
            "system was reached.",
            operation,
        )

    # ── checkout ───────────────────────────────────────────

    @_no_http_log()
    def create_checkout_session(
        self,
        *,
        user,
        package: Optional[str],
        plan: Optional[str],
        success_url: str,
        cancel_url: str,
        idempotence_key: Optional[str] = None,
        expires_in_seconds: Optional[int] = None,
    ) -> Tuple[str, str]:
        stripe = self._configured_stripe()
        if package:
            pkg = CREDIT_PACKAGES_BY_SLUG[package]
            if not stripe:
                self._refuse_unless_dev_placeholders_allowed("a package checkout")
                return self._placeholder_checkout("package", pkg.slug)
            session = stripe.checkout.Session.create(
                mode="payment",
                payment_method_types=["card"],
                success_url=success_url,
                cancel_url=cancel_url,
                client_reference_id=str(user.id),
                metadata={"user_id": str(user.id), "package": pkg.slug},
                line_items=[
                    {
                        "price_data": {
                            "currency": pkg.currency.lower(),
                            "product_data": {"name": f"Credit pack: {pkg.name}"},
                            "unit_amount": pkg.price_cents,
                        },
                        "quantity": 1,
                    }
                ],
            )
            return session["url"], session["id"]

        plan_entry = get_plan(plan)
        if plan_entry is None:
            # Same loud failure the mapping lookup gave: the serializer has
            # already rejected an unknown plan, so reaching here is a caller
            # that skipped it, not a customer typo.
            raise KeyError(plan)
        if not stripe:
            self._refuse_unless_dev_placeholders_allowed("a plan checkout")
            return self._placeholder_checkout("plan", plan_entry.slug)
        options = {}
        if idempotence_key:
            options["idempotency_key"] = idempotence_key
        if expires_in_seconds:
            seconds = min(max(int(expires_in_seconds), _EXPIRES_AT_MIN_SECONDS),
                          _EXPIRES_AT_MAX_SECONDS)
            options["expires_at"] = int(time.time()) + seconds
        session = stripe.checkout.Session.create(
            **options,
            mode="subscription",
            payment_method_types=["card"],
            success_url=success_url,
            cancel_url=cancel_url,
            client_reference_id=str(user.id),
            metadata={"user_id": str(user.id), "plan": plan_entry.slug},
            # On the subscription itself, so its events and invoices name
            # their buyer. Safe only with the routing rule of
            # services._resolve_local_subscription (a row that names another
            # subscription is never returned by user or customer).
            subscription_data={
                "metadata": {"user_id": str(user.id), "plan": plan_entry.slug}
            },
            line_items=[
                {
                    "price_data": {
                        "currency": plan_entry.currency.lower(),
                        "recurring": {"interval": "month"},
                        "product_data": {"name": plan_entry.name},
                        "unit_amount": plan_entry.price_cents,
                    },
                    "quantity": 1,
                }
            ],
        )
        return session["url"], session["id"]

    @staticmethod
    def _placeholder_checkout(kind: str, slug: str) -> Tuple[str, str]:
        """Dev-only fake, reachable solely through the opt-in hatch above."""
        return (
            f"https://example.invalid/stripe-not-configured/{kind}/{slug}",
            f"cs_dev_{slug}",
        )

    @_no_http_log()
    def expire_checkout_session(self, session_id: str) -> str:
        """Expire an open session; on a refusal, read the session to say why.

        Stripe expires only an ``open`` session. A refusal is measured with
        a retrieve: ``expired`` is ``already_expired``, no such session is
        ``missing``; anything else (complete, or open but refused) is
        ``paid``, the reading under which no second session is created (also
        when the retrieve fails). No answer to the expire call itself
        (transport, timeout, 5xx, 401/403/409/429) is
        :class:`ProviderUnavailable`: nothing was measured.
        """
        from .base import (
            CHECKOUT_ALREADY_EXPIRED,
            CHECKOUT_EXPIRED,
            CHECKOUT_MISSING,
            CHECKOUT_PAID,
        )

        stripe = self._configured_stripe()
        if not stripe:
            self._refuse_unless_dev_placeholders_allowed("a checkout session expiry")
            return CHECKOUT_EXPIRED
        if not session_id:
            return CHECKOUT_ALREADY_EXPIRED
        try:
            self._session_call(stripe, "expire", session_id)
            return CHECKOUT_EXPIRED
        except Exception as exc:  # stripe.error.* — classified by status
            if not _refused(exc):
                raise ProviderUnavailable(
                    f"expiring a checkout session: {type(exc).__name__}"
                ) from exc
        try:
            session = self._session_call(stripe, "retrieve", session_id)
        except Exception as exc:
            if _does_not_exist(exc):
                return CHECKOUT_MISSING
            if getattr(exc, "http_status", None) == 404:
                raise ProviderUnavailable(
                    "a checkout session: a 404 that does not say it is missing"
                ) from exc
            # The refusal is the provider's answer; without the session's
            # status it is read the cautious way.
            logger.warning(
                "a checkout session was not expired and could not be read (%s): "
                "treated as paid", type(exc).__name__,
            )
            return CHECKOUT_PAID
        if (session or {}).get("status") == "expired":
            return CHECKOUT_ALREADY_EXPIRED
        logger.warning(
            "a checkout session was not expired; its status is %r: treated as paid",
            (session or {}).get("status"),
        )
        return CHECKOUT_PAID

    @_no_http_log()
    def checkout_session_state(self, session_id: str) -> str:
        """``GET /v1/checkout/sessions/{id}``."""
        from .base import (
            CHECKOUT_COMPLETE,
            CHECKOUT_EXPIRED,
            CHECKOUT_MISSING,
            CHECKOUT_OPEN,
        )

        stripe = self._configured_stripe()
        if not stripe:
            raise ProviderNotConfiguredError(
                "Stripe is not configured, so a checkout session cannot be read."
            )
        try:
            state = self._session_call(stripe, "retrieve", session_id)["status"]
        except Exception as exc:  # stripe.error.* — classified by the answer
            if _does_not_exist(exc):
                return CHECKOUT_MISSING
            raise
        if state not in (CHECKOUT_OPEN, CHECKOUT_COMPLETE, CHECKOUT_EXPIRED):
            raise ProviderUnavailable("the checkout session has an unknown status")
        return state

    # ── portal ─────────────────────────────────────────────

    @_no_http_log()
    def create_portal_session(self, *, customer_id: str, return_url: str) -> str:
        stripe = self._configured_stripe()
        if not stripe:
            self._refuse_unless_dev_placeholders_allowed("the customer portal")
            return "https://example.invalid/stripe-portal-not-configured"
        if not customer_id:
            # Configured, but this user has no provider-side customer yet:
            # there is no portal to open, and saying so is the answer.
            raise NoProviderCustomerError("no provider customer to open a portal for")
        try:
            portal = stripe.billing_portal.Session.create(
                customer=customer_id,
                return_url=return_url,
            )
        except stripe.InvalidRequestError as exc:
            # In live mode Stripe refuses every portal session until the
            # account's portal settings have been saved once; that is the
            # operator's configuration, and the caller gets a 502 that says
            # the upstream cannot serve this, not a 500.
            raise ProviderNotConfiguredError(
                f"the customer portal was refused by Stripe: {exc.user_message or exc}"
            ) from exc
        return portal["url"]

    # ── subscription ───────────────────────────────────────

    #: One subscription request inside :meth:`bounded_calls`, start to end. As
    #: for the invoice lookup below, only name resolution is not bounded.
    SUBSCRIPTION_CALL_DEADLINE_SECONDS = 8.0

    @contextlib.contextmanager
    def bounded_calls(self):
        """Subscription calls use one attempt and a deadline, not the SDK's
        80-second timeout with two retries."""
        token = _bounded.set(True)
        try:
            yield
        finally:
            _bounded.reset(token)

    def _subscription_call(self, stripe, operation: str, subscription_id: str, params=None):
        """``retrieve``, ``update`` or ``cancel`` one subscription."""
        if not _bounded.get():
            method = {"update": "modify"}.get(operation, operation)
            return getattr(stripe.Subscription, method)(subscription_id, **(params or {}))
        return self._bounded_call(
            stripe, f"subscriptions.{operation}", subscription_id, params
        )

    def _session_call(self, stripe, operation: str, session_id: str):
        """``expire`` or ``retrieve`` one checkout session."""
        if not _bounded.get():
            return getattr(stripe.checkout.Session, operation)(session_id)
        return self._bounded_call(stripe, f"checkout.sessions.{operation}", session_id)

    def _bounded_call(self, stripe, path: str, object_id: str, params=None):
        """One attempt, ended at the deadline.

        ``STRIPE_LOOKUP_USES_SDK_HTTP_CLIENT`` keeps the host's SDK client; its
        own timeout then applies, still without retries.
        """
        from ..conf import billing_settings

        deadline = self.SUBSCRIPTION_CALL_DEADLINE_SECONDS
        if billing_settings.STRIPE_LOOKUP_USES_SDK_HTTP_CLIENT and stripe.default_http_client:
            http_client, watch = stripe.default_http_client, contextlib.nullcontext()
        else:
            http_client = stripe.RequestsClient(
                timeout=(self.INVOICE_PAYMENTS_SOCKET_TIMEOUT_SECONDS, deadline),
                session=self._lookup_session(),
                verify_ssl_certs=stripe.verify_ssl_certs,
                proxy=stripe.proxy,
            )
            watch = _LookupWatch(time.monotonic() + deadline)
        client = stripe.StripeClient(
            self.api_key,
            stripe_version=stripe.api_version,
            base_addresses={"api": stripe.api_base},
            max_network_retries=0,
            http_client=http_client,
        )
        with watch:
            return operator.attrgetter(path)(client)(object_id, params=params or {})

    @_no_http_log()
    def customer_exists(self, customer_id: str) -> bool:
        """``GET /v1/customers/{id}``; a deleted one is an object with ``deleted``."""
        stripe = self._configured_stripe()
        if not stripe:
            raise ProviderNotConfiguredError(
                "Stripe is not configured, so a customer cannot be read."
            )
        try:
            if _bounded.get():
                customer = self._bounded_call(stripe, "customers.retrieve", customer_id)
            else:
                customer = stripe.Customer.retrieve(customer_id)
        except Exception as exc:  # stripe.error.* — classified by the answer
            if _does_not_exist(exc):
                return False
            raise
        if customer["id"] != customer_id:
            raise ProviderUnavailable("the answer is not the customer that was asked for")
        return True

    @_no_http_log()
    def cancel_subscription(self, subscription_id: str) -> None:
        stripe = self._configured_stripe()
        if not stripe:
            # Returning here is what let the caller mark the subscription
            # cancelled locally and tell the user they are done paying while
            # Stripe kept charging — the one failure mode a cancel must not
            # have.
            self._refuse_unless_dev_placeholders_allowed("a subscription cancel")
            return
        if not subscription_id:
            # Nothing was ever created provider-side; local state is the
            # whole truth.
            return
        self._subscription_call(
            stripe, "update", subscription_id, {"cancel_at_period_end": True}
        )

    @_no_http_log()
    def cancel_subscription_now(self, subscription_id: str) -> None:
        """``DELETE /v1/subscriptions/{id}``: no proration, no final invoice.

        No idempotency key: it is a v1 DELETE, for which the SDK sends none.
        A repeat has no second effect; a canceled subscription answers
        ``resource_missing``, as an unknown one does.
        """
        stripe = self._configured_stripe()
        if not stripe:
            self._refuse_unless_dev_placeholders_allowed("a subscription cancel")
            return
        if not subscription_id:
            return
        try:
            answer = self._subscription_call(stripe, "cancel", subscription_id)
        except Exception as exc:  # stripe.error.* — classified by the answer
            if _does_not_exist(exc):
                return
            raise
        if answer["status"] != "canceled":
            raise ProviderUnavailable(
                f"the cancelled subscription is still {answer['status']!r}"
            )

    @_no_http_log()
    def resume_subscription(self, subscription_id: str) -> None:
        stripe = self._configured_stripe()
        if not stripe:
            self._refuse_unless_dev_placeholders_allowed("a subscription resume")
            return
        self._subscription_call(
            stripe, "update", subscription_id, {"cancel_at_period_end": False}
        )

    @_no_http_log()
    def fetch_subscription(self, subscription_id: str) -> Optional[dict]:
        """Re-read a Stripe subscription. ``None`` when it no longer exists.

        Refuses on an unconfigured provider rather than answering "there is
        no such subscription": a reconciliation that reads nothing and
        reports every row clean is the failure mode this exists to catch.
        """
        stripe = self._configured_stripe()
        if not stripe:
            raise ProviderNotConfiguredError(
                "Stripe is not configured, so a subscription cannot be "
                "re-read for reconciliation."
            )
        if not subscription_id:
            return None
        try:
            sub = self._subscription_call(stripe, "retrieve", subscription_id)
        except Exception as exc:  # stripe.error.InvalidRequestError et al.
            if _does_not_exist(exc):
                return None
            raise
        # The SDK returns a dict subclass; `dict(...)` is not enough — the
        # nested `items.data` entries stay StripeObjects, and the period
        # this whole reconciliation is about now lives inside them.
        return json.loads(json.dumps(sub, default=dict))

    #: The first API version with the InvoicePayment list endpoint; sent with
    #: the lookup so its answer has that shape whatever the account default.
    INVOICE_PAYMENTS_API_VERSION = "2025-03-31.basil"
    #: The whole lookup, every page included, runs while a webhook delivery
    #: waits. The provider publishes no webhook timeout, only "quickly", so
    #: the lookup gets one deadline; running out of it is a transient failure
    #: and the provider redelivers the event. Once a connection is up, a
    #: watchdog shuts its socket at the deadline, so a request, its headers
    #: and its body end then however slowly the server feeds them. Opening a
    #: connection is bounded per socket wait only: each wait is at most
    #: INVOICE_PAYMENTS_SOCKET_TIMEOUT_SECONDS, and name resolution (DNS) is
    #: not bounded at all (the system resolver has no timeout here).
    INVOICE_PAYMENTS_DEADLINE_SECONDS = 8.0
    INVOICE_PAYMENTS_SOCKET_TIMEOUT_SECONDS = 2.0
    INVOICE_PAYMENTS_MIN_PAGE_SECONDS = 0.5
    INVOICE_PAYMENTS_MAX_BODY_BYTES = 1024 * 1024
    INVOICE_PAYMENTS_MAX_PAGES = 5
    _lookup_session_cache = None

    @classmethod
    def _lookup_session(cls):
        """The lookup's own HTTP session, built once.

        Not the SDK's ``stripe.default_http_client``: the SDK fills that on its
        first call with an 80-second timeout and its own retries and
        ``Retry-After`` sleeps, none of which fit a waiting webhook.
        """
        if cls._lookup_session_cache is None:
            import requests

            from http.cookiejar import DefaultCookiePolicy

            session = requests.Session()
            session.cookies.set_policy(DefaultCookiePolicy(allowed_domains=[]))
            adapter = _lookup_adapter_class()()
            session.mount("https://", adapter)
            session.mount("http://", adapter)
            cls._lookup_session_cache = session
        return cls._lookup_session_cache

    @staticmethod
    def _lookup_transport(stripe) -> dict:
        proxy = stripe.proxy
        if isinstance(proxy, str):
            proxy = {"http": proxy, "https": proxy}
        verify = stripe.ca_bundle_path if stripe.verify_ssl_certs else False
        return {"proxies": proxy or None, "verify": verify}

    def _lookup_get(self, stripe, url: str, deadline_at: float):
        """One GET that gives up at ``deadline_at`` (monotonic): ``(status, body)``.

        ``STRIPE_LOOKUP_USES_SDK_HTTP_CLIENT`` opts into the SDK's client (the
        host's proxy session, say); its own timeout then applies, not
        ``deadline_at``.
        """
        from ..conf import billing_settings

        if billing_settings.STRIPE_LOOKUP_USES_SDK_HTTP_CLIENT and stripe.default_http_client:
            try:
                body, status, _ = stripe.default_http_client.request(
                    "get",
                    url,
                    {
                        "Authorization": f"Bearer {self.api_key}",
                        "Stripe-Version": self.INVOICE_PAYMENTS_API_VERSION,
                    },
                )
            except stripe.APIConnectionError:
                raise ProviderUnavailable("invoice payments lookup: no connection") from None
            return status, body
        import requests
        from urllib3.exceptions import HTTPError as Urllib3Error

        session = self._lookup_session()
        wait = min(self.INVOICE_PAYMENTS_SOCKET_TIMEOUT_SECONDS, deadline_at - time.monotonic())
        watch = _LookupWatch(deadline_at)
        try:
            with watch:
                response = session.get(
                    url,
                    headers={
                        "Authorization": f"Bearer {self.api_key}",
                        "Stripe-Version": self.INVOICE_PAYMENTS_API_VERSION,
                    },
                    timeout=(wait, wait),
                    allow_redirects=False,
                    stream=True,
                    **self._lookup_transport(stripe),
                )
                try:
                    body = bytearray()
                    for chunk in response.iter_content(chunk_size=8192):
                        body.extend(chunk)
                        if len(body) > self.INVOICE_PAYMENTS_MAX_BODY_BYTES:
                            raise ProviderUnavailable("invoice payments lookup: answer too large")
                        if time.monotonic() > deadline_at:
                            raise ProviderUnavailable("invoice payments lookup: out of time")
                finally:
                    response.close()
        except (requests.RequestException, Urllib3Error, OSError) as exc:
            if watch.fired:
                raise ProviderUnavailable("invoice payments lookup: out of time") from None
            raise ProviderUnavailable(
                f"invoice payments lookup: {type(exc).__name__}"
            ) from None
        finally:
            session.cookies.clear()
        if watch.fired:
            raise ProviderUnavailable("invoice payments lookup: out of time")
        return response.status_code, bytes(body)

    @_no_http_log()
    def fetch_invoice_payments(self, *, payment_intent: str) -> list[dict]:
        """``GET /v1/invoice_payments`` filtered by one payment intent.

        Raises :class:`ProviderUnavailable` (redeliver) on a connection error,
        a 3xx, 401, 409, 429, a 5xx, an answer that is not a JSON object, or
        when :data:`INVOICE_PAYMENTS_DEADLINE_SECONDS` runs out; it never
        sleeps on ``Retry-After``. Raises :class:`ProviderRejected` on any
        other 4xx: the question cannot be answered with this key.
        """
        stripe = self._configured_stripe()
        if not stripe:
            raise ProviderNotConfiguredError(
                "Stripe is not configured, so a payment cannot be tied to "
                "its invoice."
            )
        if not payment_intent:
            return []
        query = [
            ("payment[type]", "payment_intent"),
            ("payment[payment_intent]", payment_intent),
            ("limit", "100"),
        ]
        deadline_at = time.monotonic() + self.INVOICE_PAYMENTS_DEADLINE_SECONDS
        found: list[dict] = []
        after = None
        for _page in range(self.INVOICE_PAYMENTS_MAX_PAGES):
            if deadline_at - time.monotonic() < self.INVOICE_PAYMENTS_MIN_PAGE_SECONDS:
                raise ProviderUnavailable("invoice payments lookup: out of time")
            params = query + ([("starting_after", after)] if after else [])
            url = f"{stripe.api_base}/v1/invoice_payments?{urlencode(params)}"
            status, body = self._lookup_get(stripe, url, deadline_at)
            transient = (
                not 200 <= status < 300 and not 400 <= status < 500
            ) or status in (401, 409, 429)
            if transient:
                raise ProviderUnavailable(f"invoice payments lookup: HTTP {status}")
            if status >= 400:
                raise ProviderRejected(str(status), f"invoice payments lookup: HTTP {status}")
            try:
                listing = json.loads(body)
            except ValueError:
                listing = None
            if not isinstance(listing, dict):
                raise ProviderUnavailable("invoice payments lookup: answer is not a JSON object")
            page = [entry for entry in listing.get("data") or [] if isinstance(entry, dict)]
            found.extend(page)
            after = page[-1].get("id") if page else None
            if not listing.get("has_more") or not isinstance(after, str) or not after:
                return found
        logger.warning(
            "invoice payments of %s: more than %s pages, the rest not read",
            payment_intent, self.INVOICE_PAYMENTS_MAX_PAGES,
        )
        return found

    # ── webhooks ───────────────────────────────────────────

    def verify_webhook(self, payload: bytes, signature: str) -> dict:
        stripe = self._stripe_module()
        if not stripe or not self.webhook_secret:
            raise ValueError("Stripe is not configured")
        return stripe.Webhook.construct_event(payload, signature, self.webhook_secret)


class _LookupWatch:
    """Shuts the lookup's connection at its deadline, whatever it is reading.

    A socket timeout bounds one wait, not a read: a server that sends a byte
    just before each timeout keeps a header line, a body chunk or a TLS
    record open for as long as it likes. A thread waiting on the deadline
    shuts the connection's socket instead, which ends the blocked read at
    once. The connection is the one the lookup's pool hands out in this
    thread (see ``_lookup_adapter_class``); until it has a socket (while it
    connects), the watch looks again every 50 ms.
    """

    _current = threading.local()

    def __init__(self, deadline_at: float):
        self.deadline_at = deadline_at
        self.connection = None
        self.fired = False
        self._done = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name="stripe-lookup-deadline", daemon=True
        )

    def __enter__(self):
        _LookupWatch._current.watch = self
        self._thread.start()
        return self

    def __exit__(self, *exc_info):
        _LookupWatch._current.watch = None
        self._done.set()
        self._thread.join()
        return False

    @classmethod
    def attach(cls, connection) -> None:
        watch = getattr(cls._current, "watch", None)
        if watch is not None:
            watch.connection = connection

    def _run(self) -> None:
        wait = self.deadline_at - time.monotonic()
        while not self._done.wait(max(wait, 0)):
            self.fired = True
            sock = getattr(self.connection, "sock", None)
            if isinstance(sock, socket.socket):
                try:
                    # The plain socket method: ssl.SSLSocket.shutdown would
                    # also drop the TLS object under the reading thread.
                    socket.socket.shutdown(sock, socket.SHUT_RDWR)
                    return
                except OSError:
                    pass
            wait = 0.05


@functools.cache
def _watched_pool_class(pool_class):
    class WatchedPool(pool_class):
        def _get_conn(self, *args, **kwargs):
            connection = super()._get_conn(*args, **kwargs)
            _LookupWatch.attach(connection)
            return connection

    WatchedPool.__name__ = WatchedPool.__qualname__ = f"Watched{pool_class.__name__}"
    return WatchedPool


def _watch_pools(manager) -> None:
    if getattr(manager, "_stapel_lookup_watched", False):
        return
    manager.pool_classes_by_scheme = {
        scheme: _watched_pool_class(pool_class)
        for scheme, pool_class in manager.pool_classes_by_scheme.items()
    }
    manager._stapel_lookup_watched = True


@functools.cache
def _lookup_adapter_class():
    """An ``HTTPAdapter`` whose pools tell the running ``_LookupWatch`` which
    connection the request got, direct or through a proxy."""
    from requests.adapters import HTTPAdapter

    class LookupAdapter(HTTPAdapter):
        def init_poolmanager(self, *args, **kwargs):
            super().init_poolmanager(*args, **kwargs)
            _watch_pools(self.poolmanager)

        def proxy_manager_for(self, *args, **kwargs):
            manager = super().proxy_manager_for(*args, **kwargs)
            _watch_pools(manager)
            return manager

    return LookupAdapter
