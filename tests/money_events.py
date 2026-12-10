"""Shared fixtures for the money-fact suites: provider payloads and a recorder.

Each suite posts the provider's payload to the real webhook view and reads
what was emitted, so a handler that writes the ledger but announces nothing
fails as "nothing was emitted". Ids come from :func:`stripe_ids.sid`, at the
length the provider sends them.
"""

import json
from datetime import datetime, timedelta
from datetime import timezone as dt_timezone

from stapel_billing import services
from stapel_billing.conf import billing_settings
from stapel_billing.models import (
    LotSource,
    StripeWebhookEvent,
    Subscription,
    SubscriptionStatus,
    TransactionType,
)
from stapel_core.comm import action_registry

from . import stripe_payloads
from .stripe_ids import sid
from .test_webhooks import WEBHOOK_URL, JsonWebhookProvider


class LookupProvider(JsonWebhookProvider):
    """The JSON test provider, answering invoice-payment lookups from a table.

    ``invoice_payments`` maps a payment intent to the InvoicePayment objects
    the provider would list for it; ``failures`` are raised by the next
    lookups, one each; ``lookups`` records each payment intent asked for.
    """

    invoice_payments: dict = {}
    failures: list = []
    lookups: list = []

    def fetch_invoice_payments(self, *, payment_intent):
        type(self).lookups.append(payment_intent)
        if type(self).failures:
            raise type(self).failures.pop(0)
        return list(type(self).invoice_payments.get(payment_intent, []))


PROVIDER_PATH = f"{LookupProvider.__module__}.{LookupProvider.__qualname__}"

PERIOD_START = datetime(2026, 12, 1, tzinfo=dt_timezone.utc)


def json_provider(settings):
    """Route the webhook view to the JSON test provider (a fixture body)."""
    settings.STAPEL_BILLING = {
        **getattr(settings, "STAPEL_BILLING", {}),
        "PAYMENT_PROVIDER": PROVIDER_PATH,
    }
    LookupProvider.invoice_payments = {}
    LookupProvider.failures = []
    LookupProvider.lookups = []
    billing_settings.reload()
    yield
    billing_settings.reload()


def record_facts():
    """Record ``payment.completed`` / ``payment.refunded`` (a fixture body)."""
    recorders = {}
    for name in ("payment.completed", "payment.refunded"):
        bucket = []
        recorders[name] = bucket
        action_registry.subscribe(name, bucket.append)
    yield {name: bucket for name, bucket in recorders.items()}
    for name, bucket in recorders.items():
        handlers = action_registry._subscribers.get(name, [])
        if bucket.append in handlers:
            handlers.remove(bucket.append)


def _payloads(bucket):
    return [event.payload for event in bucket]


def _post(client, event):
    resp = client.post(
        WEBHOOK_URL,
        data=json.dumps(event),
        content_type="application/json",
        HTTP_STRIPE_SIGNATURE="good",
    )
    assert resp.status_code == 200, resp.content
    return resp


def _redeliver(client, event):
    """The provider sends the same event id again after we answered."""
    StripeWebhookEvent.objects.filter(stripe_event_id=event["id"]).delete()
    _post(client, event)


def _subscription(user, *, plan, seed="money"):
    return Subscription.objects.create(
        user=user,
        plan=plan,
        status=SubscriptionStatus.ACTIVE,
        stripe_subscription_id=sid("sub", seed),
        stripe_customer_id=sid("cus", seed),
        current_period_start=PERIOD_START,
        current_period_end=PERIOD_START + timedelta(days=31),
    )


def _invoice_event(
    sub,
    *,
    seed,
    billing_reason="subscription_cycle",
    amount_paid=1500,
    attempt_count=1,
    event_type="invoice.paid",
    event_seed=None,
):
    start = int(datetime.now(dt_timezone.utc).timestamp())
    obj = stripe_payloads.invoice(
        invoice_id=sid("in", seed),
        customer=sub.stripe_customer_id,
        subscription=sub.stripe_subscription_id,
        amount_paid=amount_paid,
        billing_reason=billing_reason,
        attempt_count=attempt_count,
        period_start=start,
        period_end=start + 30 * 86400,
        hosted_invoice_url=f"https://invoice.example/{seed}",
    )
    return stripe_payloads.event(
        event_type, obj, seed=event_seed or f"{event_type}:{seed}"
    )


def _invoice_payment_event(*, invoice_id, payment_intent, amount_paid, seed):
    obj = stripe_payloads.invoice_payment(
        invoice_id=invoice_id,
        payment_intent=payment_intent,
        amount_paid=amount_paid,
        seed=seed,
    )
    return stripe_payloads.event("invoice_payment.paid", obj, seed=f"inpay:{seed}")


def _plan_checkout_event(user, *, plan, amount_total, seed):
    obj = stripe_payloads.checkout_session(
        session_id=sid("cs", seed),
        mode="subscription",
        amount_total=amount_total,
        customer=sid("cus", seed),
        client_reference_id=str(user.id),
        metadata={"user_id": str(user.id), "plan": plan},
        invoice=sid("in", f"first:{seed}"),
        subscription=sid("sub", seed),
    )
    return stripe_payloads.event("checkout.session.completed", obj, seed=f"checkout:{seed}")


def _package_purchase(user, *, seed, amount_cents=1000, credits=100):
    return services.credit(
        user=user,
        credits=credits,
        type=TransactionType.CREDIT_PURCHASE,
        source=LotSource.PURCHASE,
        amount_cents=amount_cents,
        description="Purchase: Test",
        metadata={
            "package": "standard",
            "stripe_payment_intent": sid("pi", seed),
            "stripe_session_id": sid("cs", seed),
            "simulated": False,
        },
    )


def _refund_event(
    *, seed, amount=1000, refunded, event_seed=None, refunds=None, customer=None, **older
):
    """``older``: fields only API versions before 2025-03-31 send (``invoice``)."""
    obj = stripe_payloads.charge(
        charge_id=sid("ch", seed),
        payment_intent=sid("pi", seed),
        amount=amount,
        amount_refunded=refunded,
        customer=customer,
    )
    obj.update(older)
    if refunds is not None:
        obj["refunds"] = {"object": "list", "data": refunds}
    return stripe_payloads.event(
        "charge.refunded", obj, seed=event_seed or f"refund:{seed}:{refunded}"
    )


_OWN_INTENT = object()


def _dispute_event(
    *, seed, status, event_type="charge.dispute.closed", amount=1000, payment_intent=_OWN_INTENT
):
    obj = stripe_payloads.dispute(
        dispute_id=sid("du", seed),
        charge_id=sid("ch", seed),
        payment_intent=sid("pi", seed) if payment_intent is _OWN_INTENT else payment_intent,
        amount=amount,
        status=status,
    )
    return stripe_payloads.event(event_type, obj, seed=f"{event_type}:{seed}:{status}")
