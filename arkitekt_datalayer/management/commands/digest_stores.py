"""Pay what stores owe on their digests: make recorded ones final, and hash the ones still owed.

A finish records a digest when that is cheap (the object store vouched for the objects, or the
store is small); this pays the rest, smallest first, streaming only objects without a verified
checksum. It also makes digests final once their upload grant has expired: one listing per
store, no reads.

Long-running on a hub with much data, so it is not a setup job. Safe to interrupt and run
again. ``--backlog`` reads only the database; ``--until`` starts no store after a time.
"""

import datetime
import json
from typing import Any

from django.core.management.base import BaseCommand
from django.db.models import Count, Q, QuerySet, Sum
from django.utils import timezone

from arkitekt_datalayer.datalayer import get_current_datalayer
from arkitekt_datalayer.models import DatalayerStore


def live() -> "QuerySet[DatalayerStore]":
    """Finished stores of a known kind, those of deleted data excluded.

    A row without its kind (raw SQL inserts leave it empty) would be read as one object even
    when it is a prefix, so it is skipped rather than failed on every run.
    """
    return DatalayerStore.objects.filter(
        populated=True,
        orphaned_at__isnull=True,
        kind__in=list(DatalayerStore.kinds()),
    )


def owed() -> "QuerySet[DatalayerStore]":
    """Stores without a digest, or big files without their sample, smallest first."""
    return (
        live()
        .filter(
            Q(digest__isnull=True)
            | Q(kind="bigfilestore", bigfilestore__sample__isnull=True)
        )
        .order_by("size_bytes", "pk")
    )


def unfinal() -> "QuerySet[DatalayerStore]":
    """Stores whose digest can be made final: recorded, not final, and their grant expired."""
    return (
        live()
        .filter(digest__isnull=False, digest_final_at__isnull=True)
        .filter(
            Q(upload_expires_at__isnull=True) | Q(upload_expires_at__lte=timezone.now())
        )
        .order_by("pk")
    )


class Command(BaseCommand):
    """Make digests final, and hash the stores whose digest is still owed."""

    help = "Make recorded digests final, then hash every store that has none yet. Long-running; safe to interrupt and run again."

    def add_arguments(self, parser) -> None:  # noqa: ANN001 - Django's ArgumentParser
        """Declare the command's options."""
        parser.add_argument(
            "--backlog",
            action="store_true",
            help="Print what is owed as JSON ({items, bytes}) and change nothing. Reads only the database.",
        )
        parser.add_argument(
            "--until",
            type=datetime.datetime.fromisoformat,
            default=None,
            metavar="WHEN",
            help="Start no store after this time (ISO 8601): what is left stays owed for the next run.",
        )
        parser.add_argument(
            "--limit",
            type=int,
            default=None,
            metavar="N",
            help="Hash at most N stores this run.",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        """Finalize, then hash, and report what is left."""
        if options["backlog"]:
            totals = owed().aggregate(items=Count("pk"), bytes=Sum("size_bytes"))
            self.stdout.write(
                json.dumps(
                    {
                        "items": totals["items"] + unfinal().count(),
                        "bytes": totals["bytes"] or 0,
                    }
                )
            )
            return

        layer = get_current_datalayer()
        until = options["until"]
        if until is not None and until.tzinfo is None:
            until = until.astimezone()  # a time without a zone is the host's local time

        def past_deadline() -> bool:
            if until is not None and timezone.now() >= until:
                self.stdout.write(
                    f"Reached the deadline ({until.isoformat()}); the rest stays owed."
                )
                return True
            return False

        final = dropped = failed = 0
        for store in unfinal().iterator():
            if past_deadline():
                break
            try:
                done = store.finalize_digest(layer)
            except Exception as error:
                failed += 1
                self.stderr.write(f"{store.kind} {store.pk}: not finalized -- {error}")
                continue
            if done is True:
                final += 1
            elif done is False:
                dropped += 1

        stores = owed()
        if options["limit"]:
            stores = stores[: options["limit"]]
        recorded = 0
        for store in stores.iterator():
            if past_deadline():
                break
            try:
                if store.record_digest(layer, stream=True):
                    recorded += 1
                    self.stdout.write(
                        f"{store.kind} {store.pk}: {store.digest} ({store.size_bytes} bytes)"
                    )
            except Exception as error:  # one unreadable store must not stop the rest
                failed += 1
                self.stderr.write(
                    f"{store.kind} {store.pk} ({store.size_bytes} bytes): not hashed -- {error}"
                )

        self.stdout.write(
            f"{final} made final, {dropped} changed and owed again; {recorded} recorded; {failed} failed; {owed().count()} still owed."
        )
        if failed:
            raise SystemExit(1)
