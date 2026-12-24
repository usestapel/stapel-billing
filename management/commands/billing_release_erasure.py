"""Release an erasure that waits because the provider denies its objects.

An erasure ends the provider subscription and expires the open checkouts
first. When the provider knows neither the object nor its customer, the key
may belong to another account, and the erasure waits. Check that the
configured key is the one of the account that sold the subscription, then:

    manage.py billing_release_erasure <row> --actor <user id> --reason "<why>"

``<row>`` is the key the ERROR line names. The provider is asked again: a row
it can read, an unreachable provider and a rejected key are refused. (A
checkout session it does know is expired by that question.) The decision is
kept as an ``ErasureRelease`` row: who, when, why, and which row. Then have the
erasure event delivered again if it is no longer being retried.
"""

from __future__ import annotations

import uuid

from django.core.management.base import BaseCommand, CommandError

from ...account_closure import release_held_erasure


class Command(BaseCommand):
    help = (
        "Let a waiting erasure pass a row whose provider object and customer "
        "the provider does not know. Writes an audit record."
    )

    def add_arguments(self, parser):
        parser.add_argument("row", type=uuid.UUID, help="The row key from the ERROR line.")
        parser.add_argument("--actor", required=True, help="Your user id, not an e-mail.")
        parser.add_argument("--reason", required=True, help="Why; kept, no personal data.")

    def handle(self, *args, **options):
        try:
            release, created = release_held_erasure(
                options["row"], actor=options["actor"], reason=options["reason"]
            )
        except Exception as exc:
            raise CommandError(f"not released: {type(exc).__name__}: {exc}") from exc
        self.stdout.write(
            f"{'released' if created else 'already released'}: row {release.row_id}, "
            f"audit record {release.pk}"
        )
