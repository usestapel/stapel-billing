"""Find subscriptions of closed or erased accounts that may still be charged.

Read-only: local rows, no provider call, nothing written.

    manage.py billing_audit_closed_accounts

Prints a count per outcome and the primary keys of the rows that need a
person: those that look live, and those whose provider id is blank, so that
nothing here can tell whether the provider still charges.
"""

from __future__ import annotations

from django.core.management.base import BaseCommand

from ...account_closure import CANNOT_BE_JUDGED, LOOKS_LIVE, audit_closed_accounts

MEANING = {
    LOOKS_LIVE: "names a provider subscription and nothing says it stopped",
    CANNOT_BE_JUDGED: "the provider id is blank; check at the provider",
}


class Command(BaseCommand):
    help = (
        "Read-only: subscriptions of closed or erased accounts, by whether "
        "they look live, cannot be judged, or have stopped."
    )

    def handle(self, *args, **options):
        for outcome, pks in audit_closed_accounts().items():
            meaning = MEANING.get(outcome)
            self.stdout.write(
                f"{outcome}: {len(pks)}" + (f" ({meaning})" if meaning else "")
            )
            if meaning:
                for pk in pks:
                    self.stdout.write(f"  {pk}")
