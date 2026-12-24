## Quick start

```python
# settings.py
INSTALLED_APPS = [
    ...
    'stapel_billing',
]

from stapel_billing.tasks import get_billing_beat_schedule

CELERY_BEAT_SCHEDULE = {
    **get_billing_beat_schedule(),   # credit expiry, hold sweep, reconcile
}
```

Register the beat schedule (or run the three callables in `stapel_billing.tasks`
from your own cron): credits granted with an expiry only expire because
something runs. System check `stapel_billing.W105` says so if nothing does.

## Paying for host references

Besides credits, a payment can pay for **N references the host owns** in one
go (an invoice, a fee, a booking — billing never learns which). The host
declares each reference type with a quote Function, billing prices every item
server-side, sends the payment to the scope's merchant (`MERCHANT_RESOLVER`),
and announces `payment.completed` / `payment.failed` / `payment.needs_review`
with the items; the host settles. The built-in provider is `mock`
(prototype posture); a real provider is an adapter distribution
(`stapel-billing-<name>`) installed next to this one and added to
`INSTALLED_APPS`. See MODULE.md, **Reference payments** and **Provider
registry**.

## Wallets are lots

A wallet is a set of `CreditLot` rows — each one knows where its credits came
from (`purchase`, `subscription`, `grant`, `adjustment`, `hold_release`) and
when they die (`expires_at`, `NULL` = never). Spend walks the lots
**expiring-soonest first**, so a subscription bundle is used before the
non-expiring credits a customer paid cash for. `Wallet.balance` is a
maintained cache of that total, recomputed from the lots inside the same row
lock as every mutation.

```python
from stapel_billing import credit, debit, hold, capture, release
from stapel_billing.models import LotSource, TransactionType

credit(user=user, credits=3000, type=TransactionType.SUBSCRIPTION_BONUS,
       source=LotSource.SUBSCRIPTION, expires_at=sub.current_period_end)

held = hold(user=user, credits=15, type=TransactionType.AI_CHARGE,
            idempotency_key=f"mic:{recording_id}")
try:
    used = do_the_work()
except Exception:
    release(hold_id=held.id)      # credits go back with their original expiry
else:
    capture(hold_id=held.id, actual_credits=used)
```

## Granting credits by hand

Credits move without a payment more often than a payments library likes to
admit: staff testing the product, goodwill after an outage, an invoiced
agreement. There is one audited path for it, reachable from a terminal —

```
manage.py billing_grant_credits --account <id|e-mail> --credits 100 \
    --reason "staff testing" --actor ops@example.com \
    --idempotency-key grant-2026-09-16-01
```

— and the same service (`services.grant_credits`) behind the admin's **Grant
credits** action, so a grant made in a browser and a grant made over ssh are
the same ledger row: type `adjustment`, never expiring, carrying the reason
**and** the actor. The command refuses an unknown or ambiguous account, a
non-positive amount and an empty reason or actor with a non-zero exit; with an
idempotency key a repeat grants once and says so.

## Your own staff should not have to pay to test

```python
STAPEL_BILLING = {"INTERNAL_ACCOUNT_POLICY": "meter_only"}
```

An internal account is then **metered but not charged**: `debit`, `can_afford`,
`hold` and `capture` all still run, the ledger row is still written with its
type, description and metadata — and `credits_delta` is `0`, with
`metadata.waived_credits` recording what it would have cost. No credits move,
no `CreditDebt` is opened, and "what did our own testing consume this month"
is still a query. Off by default; who counts as internal is
`INTERNAL_ACCOUNT_RESOLVER` (default `is_staff or is_superuser`).

## Bus events

### Emits
| `payment.completed` | [schema](schemas/emits/payment.completed.json) | A payment transaction completed successfully. |
| `payment.failed` | [schema](schemas/emits/payment.failed.json) | A payment attempt was declined. Nothing was granted, so nothing is clawed back — the fact exists to be told to the payer. |
| `subscription.changed` | [schema](schemas/emits/subscription.changed.json) | User subscription plan or status changed. Carries `cancel_at_period_end`, which no consumer can infer from `status`. |
| `subscription.cancellation_surveyed` | [schema](schemas/emits/subscription.cancellation_surveyed.json) | A subscriber cancelled and said why: the reason code, never the comment text. Only while the cancellation survey is on. |

### Consumes
| `user.deleted` | [schema](schemas/consumes/user.deleted.json) |
| `user.deletion_initiated` | [schema](schemas/consumes/user.deletion_initiated.json) |
| `user.deletion_cancelled` | [schema](schemas/consumes/user.deletion_cancelled.json) |

This module also subscribes to **its own** `payment.completed`, `payment.failed`
and `subscription.changed` — see `stapel_billing/notifications.py`. That is not
a loop: the emit records that money moved, and the subscriber turns it into the
letter the payer is owed. It lives here rather than in each host because the
gap is identical in every host that installs this library, and the template it
asks for lives in stapel-notifications (≥ 0.20.0) because copy, channels and
languages are that module's job and not this one's.
