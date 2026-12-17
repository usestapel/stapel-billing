"""Request the duplicate-subscription letters still owed to customers.

stapel-notifications registers ``billing.duplicate_subscription`` only from
the release that ships its copy; an older one accepts the request on the bus
and drops it. The bundled subscriber therefore takes its send-once claim only
when the type is registered in its own process, and otherwise leaves the
letter owed (ERROR in the log; W114 at ``manage.py check``). After the
upgrade:

    manage.py billing_request_duplicate_notices --dry-run
    manage.py billing_request_duplicate_notices

When stapel-notifications runs as another service this process cannot see
its registry, so the claims were taken and the requests dropped there. Name
the moment the release that registers the type went live, and the letters
claimed before it are requested again:

    manage.py billing_request_duplicate_notices --requested-before 2026-12-20T10:00:00Z

Every request for one letter carries the same ``dedup_key``
(``billing.duplicate_subscription:<loser>``), so stapel-notifications
delivers at most one of them within its window (``DEDUP_DEFAULT_TTL``, 24
hours by default). Its intake claims that key before it looks the type up,
so a request it dropped for an unregistered type holds the key for that
window too: run this command at least one window after the dropped
requests, or a re-request inside it is skipped there as a duplicate. With
stapel-notifications 0.34.3 and later the wait is not needed: they free the
key when nothing was delivered.

Idempotent: a letter is requested under a fresh claim taken now, so a second
run (with the same moment, or none) requests nothing again. A duplicate a
person recorded with ``services.record_duplicate_subscription`` is not the
library's letter to send and is never requested here.
"""

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from ... import actions


class Command(BaseCommand):
    help = (
        "Request the billing.duplicate_subscription letters still owed "
        "(idempotent; --dry-run lists them)."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--requested-before",
            metavar="ISO_DATETIME",
            help=(
                "Also request again the letters claimed before this past "
                "moment: when stapel-notifications runs as another service, "
                "the moment the release registering the type went live. Run "
                "it at least 24 hours after the dropped requests, unless "
                "stapel-notifications is 0.34.3 or later."
            ),
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="List what would be requested; request and write nothing.",
        )

    def handle(self, *args, **options):
        requested_before = None
        raw = options.get("requested_before")
        if raw:
            requested_before = parse_datetime(raw)
            if requested_before is None:
                raise CommandError(f"--requested-before: not an ISO datetime: {raw!r}")
            if timezone.is_naive(requested_before):
                requested_before = timezone.make_aware(requested_before)
            if requested_before > timezone.now():
                raise CommandError(
                    "--requested-before must not be in the future: a claim "
                    "taken by this run would be older than it, and a second "
                    "run would request the same letter again."
                )
        dry_run = bool(options.get("dry_run"))

        results = actions._request_owed_duplicate_notices(
            requested_before=requested_before, dry_run=dry_run
        )
        counts = {}
        for loser, user_id, outcome in results:
            counts[outcome] = counts.get(outcome, 0) + 1
            self.stdout.write(f"{loser}  user {user_id or '-'}  {outcome}")
        summary = ", ".join(f"{n} {name}" for name, n in sorted(counts.items()))
        self.stdout.write(
            f"checked {len(results)} duplicate(s) owed a letter"
            + (f": {summary}" if summary else "")
            + (" (dry run: nothing requested)" if dry_run else "")
        )
        if counts.get(actions.NOTICE_TYPE_NOT_REGISTERED):
            self.stderr.write(
                "stapel-notifications in this process does not register "
                "billing.duplicate_subscription: upgrade it first."
            )
        if counts.get(actions.NOTICE_REFUSED):
            raise CommandError(
                f"{counts[actions.NOTICE_REFUSED]} request(s) refused by the bus; "
                "they stay owed — run again."
            )
