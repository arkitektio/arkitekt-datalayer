"""Storage tiers: where a store's bytes live, and what the object store makes of each tier.

A store records the tier it should be in (``tier``) and the one its bytes are in
(``placed_tier``). Config maps a tier to an S3 storage class; a tier it leaves out is only
recorded, so a backend without storage classes (the lab's RustFS) loses nothing but the move.
"""

import datetime
import email.utils
import re

from django.db import models
from pydantic import BaseModel, Field, model_validator


class StorageTier(models.TextChoices):
    """How hot a store's bytes are kept."""

    HOT = "hot", "Hot: read often, kept in the standard class"
    COOL = "cool", "Cool: read rarely, still readable at once"
    ARCHIVE = "archive", "Archive: kept cheapest; may need a thaw before it is read"
    AUTO = "auto", "Auto: the object store moves it by how it is read"


class TierPlacement(BaseModel):
    """What one tier is on this object store."""

    storage_class: str = Field(
        description="The S3 storage class a store's objects are rewritten into, e.g. `STANDARD_IA`, `GLACIER`, `INTELLIGENT_TIERING`."
    )
    needs_restore: bool = Field(
        default=False,
        description="Whether objects in this class must be restored before they are read (`GLACIER`, `DEEP_ARCHIVE`). A store placed here is refused to readers until thawed.",
    )
    restore_days: int = Field(
        default=7, description="How long a thawed copy stays readable."
    )
    restore_tier: str = Field(
        default="Standard",
        description="The retrieval speed a thaw asks for: `Expedited`, `Standard` or `Bulk`.",
    )


class TierPlacements(BaseModel):
    """Every tier's placement. A tier left unset is only recorded: its stores' bytes stay where they are."""

    hot: TierPlacement | None = None
    cool: TierPlacement | None = None
    archive: TierPlacement | None = None
    auto: TierPlacement | None = None

    @model_validator(mode="after")
    def _hot_is_standard(self) -> "TierPlacements":
        # A store leaving a placed tier must have somewhere to go back to.
        if self.hot is None and (self.cool or self.archive or self.auto):
            self.hot = TierPlacement(storage_class="STANDARD")
        return self

    def of(self, tier: str) -> TierPlacement | None:
        """The placement of ``tier``, if it has one."""
        return getattr(self, tier, None)


#: Classes whose objects must be restored before a GET returns them.
FROZEN_CLASSES = frozenset({"GLACIER", "DEEP_ARCHIVE"})

_EXPIRY = re.compile(r'expiry-date="([^"]+)"')


def restored_until(head: dict) -> datetime.datetime | None:
    """Until when a HEAD says an object is readable; None if it is not (yet).

    An object outside the frozen classes is readable for good, and reported as such by the far
    future; a frozen one only while a finished restore lasts.
    """
    if head.get("StorageClass") not in FROZEN_CLASSES and not head.get("ArchiveStatus"):
        return datetime.datetime.max.replace(tzinfo=datetime.UTC)
    restore = head.get("Restore") or ""
    if 'ongoing-request="false"' not in restore:
        return None
    match = _EXPIRY.search(restore)
    return email.utils.parsedate_to_datetime(match.group(1)) if match else None
