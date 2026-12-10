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

from .stripe_ids import sid
from .test_webhooks import PROVIDER_PATH, WEBHOOK_URL

PERIOD_START = datetime(2026, 12, 1, tzinfo=dt_timezone.utc)


def json_provider(settings):
    """Route the webhook view to the JSON test provider (a fixture body)."""
    settings.STAPEL_BILLING = {
        **getattr(settings, "STAPEL_BILLING", {}),
        "PAYMENT_PROVIDER": PROVIDER_PATH,
    }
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
    **extra,
):
    start = datetime.now(dt_timezone.utc)
    end = start + timedelta(days=30)
    return {
        "id": sid("evt", event_seed or f"{event_type}:{seed}"),
        "type": event_type,
        "data": {
            "object": {
                "id": sid("in", seed),
                "object": "invoice",
                "customer": sub.stripe_customer_id,
                "parent": {
                    "type": "subscription_details",
                    "subscription_details": {"subscription": sub.stripe_subscription_id},
                },
                "billing_reason": billing_reason,
                "status": "paid",
                "amount_paid": amount_paid,
                "attempt_count": attempt_count,
                "currency": "usd",
                "hosted_invoice_url": f"https://invoice.example/{seed}",
                "lines": {
                    "data": [
                        {
                            "period": {
                                "start": int(start.timestamp()),
                                "end": int(end.timestamp()),
                            }
                        }
                    ]
                },
                **extra,
            }
        },
    }


def _paid_through(payment_intent):
    """An invoice's ``payments`` list as current provider API versions send it."""
    return {
        "payments": {
            "object": "list",
            "data": [
                {
                    "object": "invoice_payment",
                    "status": "paid",
                    "payment": {"type": "payment_intent", "payment_intent": payment_intent},
                }
            ],
        }
    }


def _plan_checkout_event(user, *, plan, amount_total, seed):
    return {
        "id": sid("evt", f"checkout:{seed}"),
        "type": "checkout.session.completed",
        "data": {
            "object": {
                "id": sid("cs", seed),
                "mode": "subscription",
                "payment_status": "paid",
                "currency": "usd",
                "amount_total": amount_total,
                "customer": sid("cus", seed),
                "subscription": sid("sub", seed),
                "invoice": sid("in", f"first:{seed}"),
                "client_reference_id": str(user.id),
                "metadata": {"user_id": str(user.id), "plan": plan},
            }
        },
    }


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


def _refund_event(*, seed, amount=1000, refunded, event_seed=None, refunds=None, **extra):
    obj = {
        "id": sid("ch", seed),
        "object": "charge",
        "payment_intent": sid("pi", seed),
        "amount": amount,
        "amount_refunded": refunded,
        "refunded": refunded >= amount,
        "currency": "usd",
        **extra,
    }
    if refunds is not None:
        obj["refunds"] = {"object": "list", "data": refunds}
    return {
        "id": sid("evt", event_seed or f"refund:{seed}:{refunded}"),
        "type": "charge.refunded",
        "created": 1796000000,
        "data": {"object": obj},
    }


def _dispute_event(*, seed, status, event_type="charge.dispute.closed", amount=1000):
    return {
        "id": sid("evt", f"{event_type}:{seed}:{status}"),
        "type": event_type,
        "data": {
            "object": {
                "id": sid("dp", seed),
                "object": "dispute",
                "charge": sid("ch", seed),
                "payment_intent": sid("pi", seed),
                "amount": amount,
                "currency": "usd",
                "reason": "fraudulent",
                "status": status,
            }
        },
    }
