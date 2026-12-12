"""Move stores' bytes to the tier asked of them, and record finished thaws.

`set_tier` only records what is wanted: rewriting a zarr's chunks into another storage class is
thousands of copies, never a request's work. Each run takes every pending store one step
(see `DatalayerStore.settle_tier`); a store leaving a frozen class is thawed on one run and moved
on a later one. Run it from cron.
"""

import logging
from typing import Any

from django.core.management.base import BaseCommand
from django.db.models import F, Q

from arkitekt_datalayer.datalayer import get_current_datalayer
from arkitekt_datalayer.models import DatalayerStore

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Move stores' bytes to their asked-for tier, and record finished thaws."

    def add_arguments(self, parser) -> None:  # noqa: ANN001 - Django's ArgumentParser
        parser.add_argument(
            "--limit",
            type=int,
            default=None,
            metavar="N",
            help="Take at most N stores this run.",
        )
        parser.add_argument(
            "--dry-run", action="store_true", help="List the pending stores only."
        )

    def handle(self, *args: Any, **options: Any) -> None:
        """Take every pending store one step towards its tier."""
        pending = (
            DatalayerStore.objects.filter(populated=True, orphaned_at__isnull=True)
            .filter(~Q(tier=F("placed_tier")) | Q(thaw_requested_at__isnull=False))
            .order_by("pk")
        )
        if options["limit"]:
            pending = pending[: options["limit"]]

        datalayer = get_current_datalayer()
        outcomes: dict[str, int] = {}
        for store in pending:
            if options["dry_run"]:
                self.stdout.write(
                    f"would settle {store.bucket}/{store.key}: {store.placed_tier} -> {store.tier}"
                )
                continue
            try:
                outcome = store.settle_tier(datalayer)
            except Exception:
                logger.exception("Could not settle the tier of store %s.", store.pk)
                outcome = "failed"
            outcomes[outcome] = outcomes.get(outcome, 0) + 1

        summary = ", ".join(f"{n} {what}" for what, n in sorted(outcomes.items()))
        self.stdout.write(self.style.SUCCESS(summary or "nothing pending"))
