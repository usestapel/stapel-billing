"""Settle a row an erasure or closure waits for, by an operator's decision.

An erasure ends the provider subscription and expires the open checkouts
first. It waits when the provider knows neither the object nor its customer
(the key may belong to another account) or when the adapter cannot tell. Check
at the provider, then:

    manage.py billing_release_erasure <row> --actor <user id> --reason "<why>"

``<row>`` is the key the ERROR line names. The provider is only read. The
command prints the row, the state of its owner, what the provider says and what
it is about to do (local row keys and statuses, no provider ids), and records
the release. An open checkout session is not released; ``--expire`` expires it
at the provider instead.

A row of an account without a waiting erasure or closure is refused before the
provider is asked anything, also with ``--expire``: the flag says what to do
with a waiting row, not that the row is waiting.

Every action leaves an ``ErasureRelease`` row: who, when, why, which row. Then
have the event delivered again if it is no longer being retried.
"""

from __future__ import annotations

import uuid

from django.core.management.base import BaseCommand, CommandError

from ...account_closure import release_held_erasure


class Command(BaseCommand):
    help = (
        "Release a row that a waiting erasure or closure cannot settle with the "
        "provider, or expire its open checkout session (--expire). Writes an "
        "audit record."
    )

    def add_arguments(self, parser):
        parser.add_argument("row", type=uuid.UUID, help="The row key from the ERROR line.")
        parser.add_argument("--actor", required=True, help="Your user id, not an e-mail.")
        parser.add_argument("--reason", required=True, help="Why; kept, no personal data.")
        parser.add_argument(
            "--expire", action="store_true",
            help="Expire the open checkout session of this row at the provider.",
        )

    def handle(self, *args, **options):
        try:
            release, created = release_held_erasure(
                options["row"], actor=options["actor"], reason=options["reason"],
                expire=options["expire"],
                announce=lambda lines: self.stdout.write("\n".join(lines)),
            )
        except ValueError as exc:
            raise CommandError(f"nothing done: {exc}") from None
        self.stdout.write(
            f"done{'' if created else ' before'}: {release.action}, audit record {release.pk}"
        )
