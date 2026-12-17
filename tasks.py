"""Scheduled workers: credit expiry, hold crash-safety, balance reconciliation.

Register in Django settings::

    CELERY_BEAT_SCHEDULE = {
        **get_billing_beat_schedule(),
        ...
    }

Every task here is a plain callable first and a Celery task second, so a
deployment without Celery can drive the same three jobs from its own cron.
An unscheduled expiry is the silent half of the two-pool design: the
subscription credits that were sold as "expire at period end" simply never
do, and nothing anywhere says so — the system check
``stapel_billing.W105`` refuses to let that be discovered by an accountant.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

#: Task names as beat sees them. The system check compares against these, so
#: a rename that misses the check would be caught by the check itself.
EXPIRE_LOTS_TASK_NAME = "stapel_billing.tasks.expire_credit_lots"
EXPIRE_HOLDS_TASK_NAME = "stapel_billing.tasks.expire_holds"
RECONCILE_TASK_NAME = "stapel_billing.tasks.reconcile_wallets"
GRANT_PLAN_BUNDLES_TASK_NAME = "stapel_billing.tasks.grant_plan_bundles"
POLL_PAYMENTS_TASK_NAME = "stapel_billing.tasks.poll_payments"
#: The beat entry name ``get_billing_beat_schedule()`` gives the poll.
POLL_PAYMENTS_BEAT_ENTRY = "billing-poll-payments"
SETTLE_PLAN_CHECKOUTS_TASK_NAME = "stapel_billing.tasks.settle_plan_checkouts"
SETTLE_PLAN_CHECKOUTS_BEAT_ENTRY = "billing-settle-plan-checkouts"


def expire_credit_lots() -> int:
    """Zero every credit lot past its expiry, writing one EXPIRATION row each.

    Returns the number of credits expired. Wallets are swept one locked
    wallet at a time: the expiry is a balance mutation like any other, and
    doing it outside the lock every other operation takes would race a
    concurrent debit into a wrong ``balance_after``.
    """
    from django.db import transaction as db_transaction
    from django.utils import timezone

    from .models import CreditLot, Wallet
    from .services import _expire_due_lots

    now = timezone.now()
    wallet_ids = list(
        CreditLot.objects.filter(credits_remaining__gt=0, expires_at__lte=now)
        .values_list("wallet_id", flat=True)
        .distinct()
    )
    expired = 0
    for wallet_id in wallet_ids:
        with db_transaction.atomic():
            wallet = Wallet.objects.select_for_update().filter(pk=wallet_id).first()
            if wallet is None:
                continue
            expired += _expire_due_lots(wallet, now=timezone.now())
    logger.info(
        "expire_credit_lots: %s credit(s) expired across %s wallet(s)",
        expired,
        len(wallet_ids),
    )
    return expired


def expire_holds() -> int:
    """Release reservations nobody came back for. Returns how many.

    Crash safety, not policy: a hold is created before the work and resolved
    after it, so a worker that dies in between leaves credits reserved
    against an answer that will never arrive. The released hold is recorded
    as ``expired``, not ``released``, so "the caller gave them back" and
    "nobody ever came back" stay different facts.
    """
    from django.utils import timezone

    from .models import CreditHold, HoldStatus
    from .services import release

    now = timezone.now()
    stale = list(
        CreditHold.objects.filter(
            status=HoldStatus.HELD, expires_at__lte=now
        ).values_list("id", flat=True)
    )
    for hold_id in stale:
        release(hold_id=hold_id, expired=True)
    if stale:
        logger.warning(
            "expire_holds: released %s abandoned hold(s) — a pipeline is "
            "dying between hold and capture/release",
            len(stale),
        )
    return len(stale)


def reconcile_wallets() -> list[dict]:
    """Report wallets whose cached balance disagrees with their credit lots.

    Deliberately a report, not a repair: the cache is maintained under the
    wallet's row lock by every operation in ``services``, so a disagreement
    means something wrote a balance from outside the module or the expiry
    worker is not running. Rewriting the number to match would erase the
    only evidence of either.
    """
    from .services import reconcile_wallet_balances

    drifted = reconcile_wallet_balances()
    if drifted:
        logger.error(
            "reconcile_wallets: %s wallet(s) whose balance cache disagrees "
            "with their lots",
            len(drifted),
        )
    return drifted


def grant_plan_bundles(period_key: str | None = None) -> int:
    """Grant the current period's plan bundle to every entitled wallet.

    The half of the two-pool design that had no worker: credits were only
    ever granted by a Stripe webhook, so a plan whose bundle is not sold
    through Stripe — the free tier above all — never granted anything, and
    its ``monthly_credits_included`` was a number in a catalogue that no
    code path read.

    Safe to run as often as a host likes, and safe to run by hand: the
    grant is idempotent per (wallet, plan, period) through the same unique
    claim row the provider grants use, so a second run in the same period
    grants nothing.

    Who is entitled is a seam
    (``STAPEL_BILLING["PLAN_BUNDLE_ENTITLEMENTS"]``) because plan
    membership is host knowledge; the default resolver reads the local
    Subscription row. Returns the number of bundles actually granted.
    """
    from .services import current_period_key, grant_plan_bundle, plan_bundle_entitlements

    period = period_key or current_period_key()
    granted = 0
    seen = 0
    for row in plan_bundle_entitlements():
        seen += 1
        try:
            txn = grant_plan_bundle(
                user_id=row.get("user_id"),
                plan_slug=row["plan"],
                period_key=row.get("period_key") or period,
                credits=row.get("credits"),
                expires_at=row.get("expires_at"),
            )
        except Exception:
            # One wallet's failure is not the month's failure. The sweep is
            # re-runnable and idempotent, so the honest response to a bad
            # row is to log it and keep granting.
            logger.exception(
                "grant_plan_bundles: could not grant %s to %s",
                row.get("plan"),
                row.get("user_id"),
            )
            continue
        if txn is not None:
            granted += 1
    logger.info(
        "grant_plan_bundles: granted %s bundle(s) of %s entitled wallet(s) "
        "for period %s",
        granted,
        seen,
        period,
    )
    return granted


def _reference_payments_scheduled(reference_payments: bool | None) -> bool:
    """Whether the schedule carries ``billing-poll-payments``.

    An explicit argument wins. Otherwise the ``BILLING_REFERENCE_PAYMENTS``
    axis is read when Django settings are ready; inside a settings module
    they are not, so the axis default (off) applies and the host passes the
    value it puts into ``STAPEL_BILLING``.
    """
    if reference_payments is not None:
        return bool(reference_payments)
    from django.conf import settings

    if not settings.configured:
        from .conf import DEFAULTS

        return bool(DEFAULTS["BILLING_REFERENCE_PAYMENTS"])
    from .conf import reference_payments_on

    return reference_payments_on()


def _plan_checkouts_scheduled(plan_checkouts: bool | None = None) -> bool:
    """Whether the schedule carries ``billing-settle-plan-checkouts``.

    An explicit argument wins. With Django settings ready: the catalogue
    has plans, credit purchases are on and the payment provider reports
    itself configured. Inside a settings module they are not ready, and the
    entry is included: it is one indexed query an hour where there is
    nothing to settle.
    """
    if plan_checkouts is not None:
        return bool(plan_checkouts)
    from django.conf import settings

    if not settings.configured:
        return True
    from .catalog import get_plans
    from .conf import axis_on, credit_purchases_disabled

    if not get_plans():
        return False
    if credit_purchases_disabled() or not axis_on("BILLING_CREDIT_PURCHASES"):
        return False
    try:
        from .services import get_provider

        return bool(get_provider().is_configured())
    except Exception:  # noqa: BLE001 — a provider that cannot load sells nothing
        return False


def get_billing_beat_schedule(
    *, reference_payments: bool | None = None, plan_checkouts: bool | None = None
) -> dict:
    """Add to ``CELERY_BEAT_SCHEDULE`` in your Django settings.

    Hourly expiry rather than daily: the credits die at a moment the
    customer was told (their period end), and a daily sweep would let them
    stay spendable for up to a day past it. The reconciliation is daily —
    it is an audit, not a mechanism.

    ``billing-poll-payments`` is included only while reference payments are
    on. Called from a settings module, pass the same bool you give
    ``STAPEL_BILLING["BILLING_REFERENCE_PAYMENTS"]``::

        REFERENCE_PAYMENTS = env.bool("REFERENCE_PAYMENTS", False)
        STAPEL_BILLING = {"BILLING_REFERENCE_PAYMENTS": REFERENCE_PAYMENTS}
        CELERY_BEAT_SCHEDULE = {
            **get_billing_beat_schedule(reference_payments=REFERENCE_PAYMENTS),
        }

    A mismatch is a system check finding: E112 (axis on, no entry) or W109
    (entry, axis off), seen by ``manage.py check`` (not when a worker
    starts).

    ``billing-settle-plan-checkouts`` (hourly) retries the cancel of a
    duplicate subscription the provider has not confirmed; see
    :func:`_plan_checkouts_scheduled` for when it is included. A host that
    sells plans and builds its schedule without it gets W113.
    """
    try:
        from celery.schedules import crontab
    except ImportError as exc:  # pragma: no cover - celery is present in most envs
        raise ImportError(
            "get_billing_beat_schedule() builds celery entries and needs "
            "celery installed. Without celery, schedule the plain callables "
            "instead: stapel_billing.tasks.expire_credit_lots, "
            "stapel_billing.tasks.expire_holds and "
            "stapel_billing.tasks.reconcile_wallets are all invocable from "
            "cron."
        ) from exc

    schedule = {
        "billing-expire-credit-lots": {
            "task": EXPIRE_LOTS_TASK_NAME,
            "schedule": crontab(minute=5),          # every hour at :05
        },
        "billing-expire-holds": {
            "task": EXPIRE_HOLDS_TASK_NAME,
            "schedule": crontab(minute=25),         # every hour at :25
        },
        "billing-reconcile-wallets": {
            "task": RECONCILE_TASK_NAME,
            "schedule": crontab(hour=4, minute=40),  # daily at 04:40 UTC
        },
        # Daily rather than monthly: the grant is idempotent per period, so
        # running it every day costs one claim query per entitled wallet and
        # buys the thing a monthly cron cannot — a wallet created on the
        # 14th gets the period's bundle on the 14th, not next month.
        "billing-grant-plan-bundles": {
            "task": GRANT_PLAN_BUNDLES_TASK_NAME,
            "schedule": crontab(hour=5, minute=10),  # daily at 05:10 UTC
        },
    }
    if _reference_payments_scheduled(reference_payments):
        # Every minute: only payments whose own backoff says "due" are read,
        # so an idle deployment costs one indexed query per minute.
        schedule[POLL_PAYMENTS_BEAT_ENTRY] = {
            "task": POLL_PAYMENTS_TASK_NAME,
            "schedule": crontab(),
        }
    if _plan_checkouts_scheduled(plan_checkouts):
        schedule[SETTLE_PLAN_CHECKOUTS_BEAT_ENTRY] = {
            "task": SETTLE_PLAN_CHECKOUTS_TASK_NAME,
            "schedule": crontab(minute=45),         # every hour at :45
        }
    return schedule


def settle_plan_checkouts() -> dict:
    """Retry the cancel of every duplicate subscription not yet confirmed.

    A duplicate is cancelled right after the commit that records it; this
    is the retry when that call failed or never ran (a crash between commit
    and call). Each one is measured first, so one that already ended is
    confirmed without a second cancel.

    Then the plan checkout's abandoned rows are dropped in one DELETE:
    open-session rows past the session lifetime and leases past
    ``CHECKOUT_LEASE_SECONDS``, left by users who never checked out again.

    Returns a count per outcome, and ``plan_checkout_rows_dropped`` when
    any row was dropped.
    """
    from .services import _drop_abandoned_plan_checkout_rows, _settle_duplicate_subscriptions

    counts = _settle_duplicate_subscriptions()
    dropped = _drop_abandoned_plan_checkout_rows()
    if dropped:
        logger.info(
            "settle_plan_checkouts: dropped %s abandoned plan checkout row(s)", dropped
        )
        counts["plan_checkout_rows_dropped"] = dropped
    return counts


def poll_payments() -> dict:
    """Re-measure open reference payments whose next check is due.

    The safety net under provider callbacks: a callback that never arrived
    (outage, wrong URL, the provider's retry window closed) is found here by
    re-fetching the payment, and a create whose answer was lost is resumed
    with its idempotence key. Bounded per run (``PAYMENT_POLL_BATCH``,
    ``PAYMENT_POLL_BUDGET_SECONDS``); returns the run report.
    """
    from .payments import poll_payments as _poll

    return _poll()


try:  # pragma: no cover — exercised by whichever profile the host installs
    from celery import shared_task
except ImportError:
    pass
else:
    expire_credit_lots = shared_task(name=EXPIRE_LOTS_TASK_NAME)(expire_credit_lots)
    expire_holds = shared_task(name=EXPIRE_HOLDS_TASK_NAME)(expire_holds)
    reconcile_wallets = shared_task(name=RECONCILE_TASK_NAME)(reconcile_wallets)
    grant_plan_bundles = shared_task(name=GRANT_PLAN_BUNDLES_TASK_NAME)(
        grant_plan_bundles
    )
    poll_payments = shared_task(name=POLL_PAYMENTS_TASK_NAME)(poll_payments)
    settle_plan_checkouts = shared_task(name=SETTLE_PLAN_CHECKOUTS_TASK_NAME)(
        settle_plan_checkouts
    )


__all__ = [
    "EXPIRE_HOLDS_TASK_NAME",
    "EXPIRE_LOTS_TASK_NAME",
    "GRANT_PLAN_BUNDLES_TASK_NAME",
    "POLL_PAYMENTS_BEAT_ENTRY",
    "POLL_PAYMENTS_TASK_NAME",
    "RECONCILE_TASK_NAME",
    "SETTLE_PLAN_CHECKOUTS_BEAT_ENTRY",
    "SETTLE_PLAN_CHECKOUTS_TASK_NAME",
    "expire_credit_lots",
    "expire_holds",
    "get_billing_beat_schedule",
    "grant_plan_bundles",
    "poll_payments",
    "reconcile_wallets",
    "settle_plan_checkouts",
]
