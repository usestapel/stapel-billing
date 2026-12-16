"""Claim the references of open payments written before the reference claim.

Run it once after deploying the release that adds ``PaymentReferenceClaim``
(and again any time: a rerun changes nothing):

    manage.py billing_backfill_reference_claims --dry-run
    manage.py billing_backfill_reference_claims

A payment written before the upgrade holds no claim, so while it is still
open a second payer could start another payment for its reference. Each
open (``created`` / ``pending``) payment claims every reference whose type
does not allow repeat payments, oldest payment first, under its row lock.
A reference another payment already claims is reported (``contested``) and
left with that payment; a person looks at the pair.

Contested pairs are printed one per line and not kept anywhere else: save
the output. A payment whose claim waits too long on another transaction
(``busy``) is left as it was; run the command again.

Paid payments are not claimed: a reference with a succeeded payment that
is not refunded in full is refused as ``paid`` from the payment itself,
claim or not. Ended payments must not hold their references.
"""

from django.core.management.base import BaseCommand
from django.db import IntegrityError, transaction

from ... import payments
from ...models import Payment, PaymentReferenceClaim


class Command(BaseCommand):
    help = "Claim the references of open payments written before the reference claim."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true",
                            help="Report what would be claimed; write nothing.")

    def handle(self, *args, **options):
        dry_run = bool(options.get("dry_run"))
        claimed = contested = busy = 0
        open_ids = (Payment.objects.filter(status__in=payments._OPEN)
                    .order_by("created_at", "pk").values_list("pk", flat=True))
        for pk in list(open_ids):
            try:
                with transaction.atomic():
                    took, lines = self._claim(pk, dry_run)
            except Exception as exc:
                if not payments._lock_conflict(exc):
                    raise
                busy += 1
                self.stdout.write(f"busy: payment {pk} lost a lock wait; nothing written, "
                                  "run the command again")
                continue
            for line in lines:
                self.stdout.write(line)
            claimed += took
            contested += len(lines)
        prefix = "dry run: " if dry_run else ""
        self.stdout.write(f"{prefix}claimed {claimed}, contested {contested}, busy {busy}")

    def _claim(self, pk, dry_run):
        """Claim open payment *pk*'s references under its row lock: (claimed,
        contested lines). A live create's claim not committed yet is waited
        for at most ``PAYMENT_CLAIM_LOCK_TIMEOUT_MS``."""
        took, lines = 0, []
        payment = Payment.objects.select_for_update().filter(pk=pk).first()
        if payment is None or payment.status not in payments._OPEN:
            return took, lines
        pairs = sorted(set(payment.items.values_list("reference_type", "reference_key")))
        for ref_type, ref_key in pairs:
            if payments.allows_repeat_payments(ref_type):
                continue
            holder = (PaymentReferenceClaim.objects
                      .filter(reference_type=ref_type, reference_key=ref_key)
                      .values_list("payment_id", flat=True).first())
            if holder == payment.pk:
                continue
            if holder is not None:
                lines.append(f"contested {ref_type}:{ref_key}: payment {payment.pk} is open, "
                             f"payment {holder} holds the claim")
                continue
            if dry_run:
                took += 1
                continue
            try:
                with transaction.atomic(), payments._short_lock_wait():
                    payments._insert_claim(payment, ref_type, ref_key)
            except IntegrityError:
                lines.append(f"contested {ref_type}:{ref_key}: payment {payment.pk} is open, "
                             "another payment claimed it meanwhile")
                continue
            took += 1
        return took, lines
