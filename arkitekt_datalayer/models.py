import logging
from collections.abc import Iterable, Iterator
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any, ClassVar, cast

from django.conf import settings
from django.db import models, transaction
from django.db.models.fields.related_descriptors import ForwardManyToOneDescriptor
from django.db.models.functions import Now
from django.db.models.query import ModelIterable
from django.utils import timezone

from arkitekt_datalayer import base_models, sporadik
from arkitekt_datalayer import digest as digests
from arkitekt_datalayer import fabriks as fabriks_format
from arkitekt_datalayer import konnektion as konnektion_format
from arkitekt_datalayer.datalayer import (
    AccessGrant,
    Datalayer,
    ListedObject,
    load_config,
)
from arkitekt_datalayer.tiers import StorageTier

if TYPE_CHECKING:
    from types_boto3_s3.type_defs import FileobjTypeDef


logger = logging.getLogger(__name__)


SPARSE_BLOCK_KEY = sporadik.BLOCK_KEY
SPARSE_INDEXED_AXIS = sporadik.INDEXED_AXIS
sparse_layout_path = sporadik.layout_path


def as_kinds(
    rows: "list[DatalayerStore]", annotations: Iterable[str] = ()
) -> "list[DatalayerStore]":
    """``rows`` with every base row replaced by its kind's row, in order: one query per kind.

    What a base row was loaded with -- its select_related relations, its annotations -- is
    carried over. A row of an unknown kind stays the base.
    """
    by_kind: dict[str, dict[int, DatalayerStore]] = {}
    for row in rows:
        if type(row) is DatalayerStore:
            by_kind.setdefault(str(row.kind), {})[row.pk] = row
    if not by_kind:
        return rows
    names = list(annotations)
    known = DatalayerStore.kinds()
    real: dict[int, DatalayerStore] = {}
    for kind, held in by_kind.items():
        model = known.get(kind)
        if model is None:
            continue
        for found in model.objects.filter(pk__in=held):
            base = held[found.pk]
            found._state.fields_cache.update(base._state.fields_cache)  # type: ignore[attr-defined] -- a dict, unstubbed
            for name in names:
                setattr(found, name, getattr(base, name))
            real[found.pk] = found
    return [
        real.get(row.pk, row) if type(row) is DatalayerStore else row for row in rows
    ]


class StoreIterable(ModelIterable):
    """Rows of the base come back as their kind, a chunk at a time (``iterator()`` too)."""

    CHUNK = 100

    def __iter__(self) -> Iterator[models.Model]:
        rows = super().__iter__()
        queryset = self.queryset  # type: ignore[attr-defined] -- set by BaseIterable, unstubbed
        if queryset.model is not DatalayerStore:
            yield from rows
            return
        annotations = list(queryset.query.annotations)
        chunk: list[DatalayerStore] = []
        for row in rows:
            chunk.append(cast("DatalayerStore", row))
            if len(chunk) == self.CHUNK:
                yield from as_kinds(chunk, annotations)
                chunk = []
        yield from as_kinds(chunk, annotations)


class StoreQuerySet(models.QuerySet):
    """Stores as their kinds."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._iterable_class = StoreIterable

    def delete(self) -> tuple[int, dict[str, int]]:
        """Delete through the base rows: the collector files a batch under its first row's model, so mixed kinds must not reach it."""
        plain = self._chain()  # type: ignore[attr-defined] -- QuerySet's, unstubbed
        plain._iterable_class = ModelIterable
        return models.QuerySet.delete(plain)


class DatalayerStore(models.Model):
    """An object stored behind the S3-backed datalayer.

    One table per kind and this base for what they share. Rows of the base come back as their
    kind, through ``objects`` and through every FK to the base (:func:`store_fks_as_kinds`);
    the base manager stays plain, so deletes collect base rows.
    """

    objects = models.Manager.from_queryset(StoreQuerySet)()

    kind = models.CharField(
        max_length=100,
        editable=False,
        db_default="",
        default="",
        help_text="Which kind's table holds the rest of it: the kind's model name, set on save",
    )

    #: The logical datalayer bucket this kind of store lives in -- the key
    #: ``Datalayer.get_bucket_config`` takes, and the value written to the ``bucket`` column.
    #: A ClassVar because it is a property of the *type*, not of a row: the column records what
    #: a store was written with, this records where its kind belongs. Declared so
    #: :func:`Datalayer.prefix_bucket_keys` can derive which buckets hold prefixes from the
    #: classes themselves rather than from a literal that has to be remembered.
    bucket_key: ClassVar[str] = ""

    #: Whether ``key`` names a *prefix* -- a directory of objects -- rather than one object.
    #: A ClassVar, so it is not queryable and does not need to be: ``DatalayerStore.objects``
    #: returns each row as its kind, and this is read off each.
    #: Read by ``purge_bytes`` to choose object vs prefix deletion, and -- through
    #: ``bucket_key`` above -- by the grant builder to decide whether a grant must cover a whole
    #: tree. **Both halves matter**: a prefix store whose grants are object-scoped cannot list
    #: or write its own children, and one whose deletion is object-scoped leaks every byte it
    #: ever wrote, because ``DeleteObject`` on a prefix succeeds having removed nothing.
    is_prefix: ClassVar[bool] = False

    organization = models.ForeignKey(
        "authentikate.Organization",
        on_delete=models.CASCADE,
        help_text="The organization this store belongs to.",
    )
    creator = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
        help_text="The user who requested the upload grant, whose storage quota the bytes count against. Null for stores written before this was recorded.",
    )
    path = models.CharField(
        max_length=1000,
        null=True,
        blank=True,
        help_text="The object-store URI of the file",
        unique=True,
    )
    key = models.CharField(
        max_length=1000, help_text="The object key/path within the datalayer bucket."
    )
    bucket = models.CharField(
        max_length=1000, help_text="The datalayer bucket/service this store belongs to."
    )
    original_file_name = models.CharField(
        max_length=1000,
        null=True,
        blank=True,
        help_text="The original client-provided file name.",
    )
    content_type = models.CharField(
        max_length=255,
        null=True,
        blank=True,
        help_text="The client-provided content type for the uploaded file.",
    )
    # `db_default` as well as `default`: rows are also inserted by raw SQL (rekuest's takt), which
    # never sees a Python default.
    populated = models.BooleanField(
        default=False,
        db_default=False,
        help_text="Whether the store has been populated with a valid path and is ready for use.",
    )
    max_bytes = models.BigIntegerField(
        null=True,
        blank=True,
        help_text=(
            "The byte budget the upload grant advertised for this store, recorded so the advertised number and the delivered one can be compared. **Advertised, not enforced**: a "
            "session policy scopes what a credential may write, never how much, so S3 accepts an upload that exceeds this and `finish` accepts it as valid"
        ),
    )
    size_bytes = models.BigIntegerField(
        null=True,
        blank=True,
        help_text="How many bytes this store actually holds, measured when the upload was finished. Null while an upload is unfinished, or for stores written before this was recorded",
    )
    orphaned_at = models.DateTimeField(
        null=True,
        blank=True,
        db_index=True,
        help_text=(
            "When the last data row referencing this store was deleted, or null while it is still in use. A *candidate* for garbage collection, not an authority: "
            "`purge_orphaned_stores` re-checks for referrers before deleting anything, and clears this again if the store was re-attached in the meantime"
        ),
    )
    tier = models.CharField(
        max_length=16,
        choices=StorageTier.choices,
        default=StorageTier.HOT,
        db_default=StorageTier.HOT,
        help_text="The tier this store should be in. `apply_tiers` moves its bytes there",
    )
    placed_tier = models.CharField(
        max_length=16,
        choices=StorageTier.choices,
        default=StorageTier.HOT,
        db_default=StorageTier.HOT,
        help_text="The tier this store's bytes are in now",
    )
    tiered_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the bytes reached `placed_tier`. Null: never moved",
    )
    thaw_requested_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When a readable copy of this store's frozen objects was asked for. Null while none is pending",
    )
    thawed_until = models.DateTimeField(
        null=True,
        blank=True,
        help_text="Until when a thawed copy is readable. A store in a frozen tier is unreadable outside it",
    )
    # `db_default` for the reason `populated` gives: raw SQL inserts never see a Python default.
    created_at = models.DateTimeField(
        auto_now_add=True,
        db_default=Now(),
        help_text="When the upload grant that made this store was requested.",
    )
    upload_expires_at = models.DateTimeField(
        null=True,
        blank=True,
        db_index=True,
        help_text=(
            "Until when the upload may still be written and finished: the last grant's expiry plus slack. Null for a store the server wrote itself. "
            "An unfinished store past this is abandoned, and `purge_orphaned_stores` deletes its bytes and its row"
        ),
    )
    declared_bytes = models.BigIntegerField(
        null=True,
        blank=True,
        help_text=(
            "The size the client declared when it asked for the grant, if it declared one. Reserved against the quota while the upload is in flight, "
            "and a ceiling at finish: a store that delivered more is refused and its bytes deleted"
        ),
    )
    # Nullable for the reason `populated` gives, and because a store without a digest is one
    # not hashed yet, not a broken one.
    digest = models.CharField(
        max_length=64,
        null=True,
        blank=True,
        db_index=True,
        help_text=(
            "What the bytes are (`digest_algorithm`): an object's SHA-256 composite over parts cut at `digest.part_size_for(size)`, or a prefix store's SHA-256 over its "
            "manifest. Read off the object store's verified checksums where the upload sent them, hashed here otherwise. Null while owed"
        ),
    )
    digest_algorithm = models.CharField(
        max_length=64,
        null=True,
        blank=True,
        help_text="How `digest` was computed: `sha256-composite` or `sha256-manifest`",
    )
    digested_at = models.DateTimeField(
        null=True, blank=True, help_text="When `digest` was recorded. Null while owed"
    )
    digest_newest_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="The newest `LastModified` among the hashed objects, on the object store's clock. A later one means an object changed after the digest",
    )
    digest_final_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "When the digest became final: the upload grant had expired, so nothing can write here any more, and nothing had changed since it was taken. "
            "Null while it could still change"
        ),
    )

    #: Objects no larger than this in total are hashed when an upload is finished, if the
    #: object store did not already vouch for their digests. The rest is owed to `digest_stores`.
    inline_digest_bytes: ClassVar[int] = 64 * 1024 * 1024
    #: A prefix store with more objects than this is digested by `digest_stores`, not by its
    #: finish: each object costs a HEAD.
    inline_digest_objects: ClassVar[int] = 256

    def build_store_path(self, datalayer: Datalayer | None = None) -> str:
        """Return the canonical object-store URI for this store."""
        layer = datalayer or Datalayer()
        return layer.build_store_path(self.bucket, self.key)

    def refuse_unreadable(self) -> None:
        """Refuse read credentials for a store that is not, or no longer, data.

        An unfinished upload has not been checked, and an orphaned store is data someone
        deleted: it stays only for the grace period, as a chance to undo, not as something to
        go on reading.

        Raises:
            PermissionError: If the store is unfinished or orphaned.
        """
        if not self.populated:
            raise PermissionError(
                f"{type(self).__name__} {self.pk} is an unfinished upload, so there is nothing to read yet."
            )
        if self.orphaned_at is not None:
            raise PermissionError(
                f"{type(self).__name__} {self.pk} belongs to deleted data, so it is not readable."
            )
        if self.frozen():
            raise PermissionError(
                f"{type(self).__name__} {self.pk} is archived in a class that must be thawed before it is read."
            )

    def frozen(self) -> bool:
        """Whether the bytes sit in a class that must be restored to be read, with no thawed copy."""
        placement = load_config().tiers.of(self.placed_tier)
        if placement is None or not placement.needs_restore:
            return False
        return self.thawed_until is None or self.thawed_until <= timezone.now()

    def set_tier(self, tier: str) -> None:
        """Ask for ``tier``. A move the object store has nothing to do for lands at once; others wait for `apply_tiers`."""
        self.tier = tier
        fields = ["tier"]
        placements = load_config().tiers
        source, target = placements.of(self.placed_tier), placements.of(tier)
        if target is None or (
            source is not None and source.storage_class == target.storage_class
        ):
            self.placed_tier, self.tiered_at = tier, timezone.now()
            fields += ["placed_tier", "tiered_at"]
        self.save(update_fields=fields)

    def thaw(self, datalayer: Datalayer | None = None) -> int:
        """Ask for a readable copy of the frozen bytes, and return how many objects were asked for.

        `apply_tiers` records when the copy is ready, in ``thawed_until``.
        """
        placement = load_config().tiers.of(self.placed_tier)
        if placement is None or not placement.needs_restore:
            return 0
        asked = (datalayer or Datalayer()).restore_objects(
            self.bucket,
            self.key,
            prefix=self.is_prefix,
            days=placement.restore_days,
            speed=placement.restore_tier,
        )
        self.thaw_requested_at = timezone.now()
        self.save(update_fields=["thaw_requested_at"])
        return asked

    def settle_tier(self, datalayer: Datalayer) -> str:
        """Take one step towards ``tier``: record a finished thaw, thaw what must be, move the bytes.

        Returns what happened: ``thawing``, ``settled`` or ``moved``.
        """
        if self.thaw_requested_at is not None:
            until = datalayer.readable_until(
                self.bucket, self.key, prefix=self.is_prefix
            )
            if until is None:
                return "thawing"
            self.thawed_until, self.thaw_requested_at = until, None
            self.save(update_fields=["thawed_until", "thaw_requested_at"])
        if self.tier == self.placed_tier:
            return "settled"
        placements = datalayer.config.tiers
        source, target = placements.of(self.placed_tier), placements.of(self.tier)
        if target is not None and (
            source is None or source.storage_class != target.storage_class
        ):
            # A frozen object cannot be copied: thaw it first, move it on a later run.
            if self.frozen():
                if self.thaw_requested_at is None:
                    self.thaw(datalayer)
                return "thawing"
            datalayer.restyle_objects(
                self.bucket,
                self.key,
                prefix=self.is_prefix,
                storage_class=target.storage_class,
            )
        self.placed_tier, self.tiered_at, self.thawed_until = (
            self.tier,
            timezone.now(),
            None,
        )
        self.save(update_fields=["placed_tier", "tiered_at", "thawed_until"])
        return "moved"

    def grant_read_access(self, datalayer: Datalayer) -> AccessGrant:
        """Return temporary credentials for reading this store."""
        return datalayer.generate_file_read_url(
            self.bucket, self.key, store_id=str(self.pk)
        )

    def fill_info(self, datalayer: Datalayer | None = None) -> None:
        """Finalize the store after a successful upload."""
        raise NotImplementedError("Subclasses must implement fill_info()")

    def purge_bytes(self, datalayer: Datalayer | None = None) -> int:
        """Delete this store's objects from S3, and return how many went.

        Prefix-aware: a zarr is a directory of chunks and needs list-then-batch-delete, where
        every other store is a single key. Idempotent, so a retry after a partial failure is
        safe -- deleting an absent key is a no-op.
        """
        layer = datalayer or Datalayer()
        # Parts of an interrupted multipart upload are invisible to the listing below, so they
        # are aborted first or they outlive the store.
        layer.abort_incomplete_uploads(self.bucket, self.key, prefix=self.is_prefix)
        if self.is_prefix:
            return layer.delete_prefix(self.bucket, self.key)
        layer.delete_object(self.bucket, self.key)
        return 1

    def measure_bytes(self, datalayer: Datalayer | None = None) -> int:
        """Return how many bytes this store actually occupies in S3.

        Prefix-aware for the same reason as :meth:`purge_bytes`: a zarr is a directory, so its
        size is the sum over a listing, while every other store is one key and a HEAD answers.

        This is the only thing that can check an upload against the ``max_bytes`` its grant
        advertised, because nothing at write time can. A session policy scopes *what* a
        credential may write, not *how much* -- ``s3:PutObject`` takes no size condition -- so a
        cap is measurable after the fact or not at all.
        """
        layer = datalayer or Datalayer()
        if self.is_prefix:
            return layer.measure_prefix_bytes(self.bucket, self.key)
        return layer.get_object_size(
            self.bucket, layer.build_object_key(self.bucket, self.key)
        )

    def measured_size(self, datalayer: Datalayer | None = None) -> int | None:
        """This store's size on disk, or ``None`` if it could not be read. Never raises.

        The non-fatal wrapper around :meth:`measure_bytes`, and the one every ``fill_info``
        calls. By the time a store is finalized its bytes are already in the bucket, so
        refusing the upload over a failed accounting read would lose the data to protect a
        number. A store whose size cannot be measured is still a finished store; ``size_bytes``
        stays null and says exactly that.
        """
        try:
            return self.measure_bytes(datalayer)
        except Exception:
            logger.warning(
                "Could not measure the bytes held by %s store %s; leaving size_bytes unset.",
                self.bucket,
                self.pk,
                exc_info=True,
            )
            return None

    def measured_listing(self, datalayer: Datalayer) -> "list[ListedObject] | None":
        """The prefix's objects, or ``None`` if they could not be listed. Never raises.

        :meth:`measured_size` for a prefix store, keeping the listing so the digest that
        follows does not list again.
        """
        try:
            return datalayer.list_store_objects(self.bucket, self.key, prefix=True)
        except Exception:
            logger.warning(
                "Could not list the objects of %s store %s; leaving size_bytes unset.",
                self.bucket,
                self.pk,
                exc_info=True,
            )
            return None

    def measure_declared(self, datalayer: Datalayer) -> int:
        """Measure a single-object store strictly, and refuse one over the size it declared.

        The finish path of an object store, where :meth:`measured_size` is the wrong tool: a
        missing object there is not an accounting hiccup but an upload that never happened,
        and a store marked ready over it is a store with nothing in it. An object larger than
        what its grant was asked for is refused and deleted -- the declared size is what the
        quota admitted, so keeping the rest would be storing bytes the quota never saw.

        Raises:
            FileNotFoundError: If nothing was uploaded.
            ValueError: If the object is larger than the declared size.
        """
        size = self.measure_bytes(datalayer)
        if self.declared_bytes is not None and size > self.declared_bytes:
            self.purge_bytes(datalayer)
            raise ValueError(
                f"{type(self).__name__} {self.pk} holds {size} bytes, more than the {self.declared_bytes} its upload declared. The upload was refused and its bytes deleted; ask for a grant with the real size."
            )
        return size

    def delete(self, *args: Any, **kwargs: Any) -> tuple[int, dict[str, int]]:
        """Delete the remote objects, then the row.

        **This purges immediately and ignores the grace period.** It is the "I mean it, now"
        path; the ordinary route is to let a data-row deletion flag the store and let
        `purge_orphaned_stores` collect it, which is what every delete mutation does. Nothing
        in `core.mutations` calls this.

        Bytes first, then the row, deliberately: bytes gone with the row still present is
        recoverable by re-running the sweep, while the row gone with bytes left is a leak
        nothing points at any more. A failure therefore propagates rather than being logged
        and swallowed -- the old behaviour dropped the row anyway and left the bytes orphaned
        with no record of them.
        """
        self.purge_bytes()
        self._bytes_purged = True
        return super().delete(*args, **kwargs)

    def read_bytes(
        self, datalayer: Datalayer | None = None, *, max_bytes: int | None = None
    ) -> bytes:
        """This store's object, read with service credentials. Single-object stores only.

        Raises:
            ValueError: If this is a prefix store, which has no one object to read.
            FileNotFoundError: If nothing was uploaded.
        """
        if self.is_prefix:
            raise ValueError(
                f"{type(self).__name__} {self.pk} is a prefix store, so it has no single object to read."
            )
        layer = datalayer or Datalayer()
        return layer.read_object(self.bucket, self.key, max_bytes=max_bytes)

    def record_digest(
        self,
        datalayer: Datalayer | None = None,
        *,
        stream: bool = False,
        listed: "list[ListedObject] | None" = None,
    ) -> bool:
        """Record what the bytes are, as far as that is cheap -- or, with ``stream``, whatever it costs.

        One listing, then a HEAD per object (in parallel) for the SHA-256 the object store
        verified when the object was written. An object without a usable one is streamed
        once, when the store is small (:attr:`inline_digest_bytes`) or ``stream`` says to.
        A prefix store over :attr:`inline_digest_objects` is left owed unless ``stream``.

        Returns:
            Whether the store now has its digest. Not when an object changed during the
            read, or when the rest is owed.

        Raises:
            FileNotFoundError: If a single-object store has no object, or one vanished.
            ValueError: If an object is not the size it was listed at.
        """
        layer = datalayer or Datalayer()
        started = timezone.now()
        if listed is None:
            listed = layer.list_store_objects(
                self.bucket, self.key, prefix=self.is_prefix
            )
        if not self.is_prefix and not listed:
            raise FileNotFoundError(
                f"{type(self).__name__} {self.pk} has no object, so there is nothing to digest."
            )
        if self.is_prefix and not stream and len(listed) > self.inline_digest_objects:
            return False
        heads = layer.head_objects(
            self.bucket, self.key, [item.key for item in listed], prefix=self.is_prefix
        )
        found: dict[str, str] = {}
        for item in listed:
            head = heads[item.key]
            # HEAD's LastModified has whole seconds, the listing's milliseconds.
            if (
                head.size != item.size
                or head.last_modified > item.last_modified.replace(microsecond=0)
            ):
                return False  # written again since the listing: next time
            digest = digests.digest_from_checksum(head.checksum_sha256, item.size)
            if digest is not None:
                found[item.key] = digest
        missing = {item.key: item.size for item in listed if item.key not in found}
        if missing and not stream and sum(missing.values()) > self.inline_digest_bytes:
            return False
        found.update(
            layer.object_digests(self.bucket, self.key, missing, prefix=self.is_prefix)
        )

        entries = [
            digests.ManifestEntry(item.key, item.size, item.etag, found[item.key])
            for item in listed
        ]
        if self.is_prefix:
            self.digest = digests.manifest_digest(entries)
            self.digest_algorithm = digests.MANIFEST_ALGORITHM
        else:
            self.digest = entries[0].digest
            self.digest_algorithm = digests.ALGORITHM
        now = timezone.now()
        self.digested_at = now
        self.digest_newest_at = max(
            (item.last_modified for item in listed), default=None
        )
        # A grant that had expired before the listing can have written nothing since.
        closed = self.upload_expires_at is None or self.upload_expires_at <= started
        self.digest_final_at = now if closed else None
        with transaction.atomic():
            ObjectManifest.objects.update_or_create(
                store_id=self.pk,
                defaults={
                    "entries": digests.encode_manifest(entries),
                    "entry_count": len(entries),
                },
            )
            self.save(update_fields=self.DIGEST_FIELDS)
        return True

    DIGEST_FIELDS: ClassVar[list[str]] = [
        "digest",
        "digest_algorithm",
        "digested_at",
        "digest_newest_at",
        "digest_final_at",
    ]

    def try_record_digest(
        self,
        datalayer: Datalayer | None = None,
        *,
        listed: "list[ListedObject] | None" = None,
    ) -> None:
        """:meth:`record_digest`, as a finish does it: a failure leaves the digest owed and the upload finished.

        ``listed`` is a listing the finish already made, so the prefix is not listed twice.
        """
        if self.digest is not None:
            return
        try:
            self.record_digest(datalayer, listed=listed)
        except Exception:
            logger.warning(
                "%s %s was finished, but its digest could not be recorded; `digest_stores` will try again.",
                type(self).__name__,
                self.pk,
                exc_info=True,
            )

    def finalize_digest(self, datalayer: Datalayer | None = None) -> bool | None:
        """Make the digest final once the grant has expired, if nothing changed since it was taken.

        One listing, no HEAD and no read: the same keys, sizes and ETags as the manifest, and
        nothing modified after :attr:`digest_newest_at`. A store that changed loses its digest,
        which is owed again.

        Returns:
            ``True`` when final, ``False`` when the digest was dropped, ``None`` when it is too
            early (the grant is still valid) or there is no digest.
        """
        if self.digest is None or self.digest_final_at is not None:
            return None
        started = timezone.now()
        if self.upload_expires_at is not None and self.upload_expires_at > started:
            return None
        layer = datalayer or Datalayer()
        listed = layer.list_store_objects(self.bucket, self.key, prefix=self.is_prefix)
        manifest = ObjectManifest.objects.filter(store_id=self.pk).first()
        if manifest is None and self.adopt_legacy_digest(listed):
            return True
        recorded = (
            {(entry.key, entry.size, entry.etag) for entry in manifest.decoded()}
            if manifest is not None
            else None
        )
        newest = max((item.last_modified for item in listed), default=None)
        unchanged = (
            recorded == {(item.key, item.size, item.etag) for item in listed}
            and newest == self.digest_newest_at
        )
        if unchanged:
            self.digest_final_at = timezone.now()
            self.save(update_fields=["digest_final_at"])
            return True
        logger.warning(
            "%s %s changed after its digest was taken; it is owed again.",
            type(self).__name__,
            self.pk,
        )
        with transaction.atomic():
            ObjectManifest.objects.filter(store_id=self.pk).delete()
            self.digest = self.digest_algorithm = None
            self.digested_at = self.digest_newest_at = None
            self.save(update_fields=self.DIGEST_FIELDS)
        return False

    def adopt_legacy_digest(self, listed: "list[ListedObject]") -> bool:
        """Make final a big-file digest recorded before manifests existed, if the object is older than it.

        Compares the object store's clock with ours, which only these rows need: everything
        digested since carries its own `digest_newest_at`.
        """
        if (
            self.is_prefix
            or len(listed) != 1
            or self.digested_at is None
            or listed[0].last_modified > self.digested_at
        ):
            return False
        item = listed[0]
        with transaction.atomic():
            ObjectManifest.objects.create(
                store_id=self.pk,
                entries=digests.encode_manifest(
                    [digests.ManifestEntry("", item.size, item.etag, str(self.digest))]
                ),
                entry_count=1,
            )
            self.digest_newest_at = item.last_modified
            self.digest_final_at = timezone.now()
            self.save(update_fields=["digest_newest_at", "digest_final_at"])
        return True

    @classmethod
    def kinds(cls) -> "dict[str, type[DatalayerStore]]":
        """Every store kind, by the model name its rows record."""
        found: dict[str, type[DatalayerStore]] = {}
        stack = list(cls.__subclasses__())
        while stack:
            model = stack.pop()
            if not model._meta.abstract:  # type: ignore[attr-defined]
                found[model._meta.model_name] = model  # type: ignore[attr-defined]
            stack.extend(model.__subclasses__())
        return found

    def save(self, *args: Any, **kwargs: Any) -> None:
        """Record the kind the row is of."""
        if not self.kind:
            self.kind = self._meta.model_name  # type: ignore[attr-defined]
        super().save(*args, **kwargs)

    def as_kind(self) -> "DatalayerStore":
        """This row as its kind: itself, unless it was read as the base (a ``select_related``)."""
        if type(self) is not DatalayerStore:
            return self
        model = DatalayerStore.kinds().get(str(self.kind))
        return self if model is None else model.objects.get(pk=self.pk)

    def get_upload_file_name(self) -> str:
        """Return the client-visible filename to use in multipart uploads."""
        if self.original_file_name:
            return PurePosixPath(self.original_file_name).name

        return self.key.rsplit("/", 1)[-1]


class BigFileStore(DatalayerStore):
    """A large file stored behind the S3-backed datalayer."""

    objects: models.Manager["BigFileStore"]  # type: ignore[assignment]

    bucket_key: ClassVar[str] = "bigfile"

    # Nullable: rows are also inserted by raw SQL (rekuest's takt).
    sample = models.CharField(
        max_length=64,
        null=True,
        blank=True,
        db_index=True,
        help_text=(
            "A fingerprint of the size and three windows of the object (`digest.sample_of`), read here: what a client computes before uploading, to ask whether "
            "the file may already be stored. A candidate, not a proof -- the digest settles it"
        ),
    )

    def grant_read_access(self, datalayer: Datalayer) -> base_models.BigFileAccessGrant:
        """Return temporary credentials for reading this big file."""
        return datalayer.generate_bigfile_access_grant(self)

    def record_digest(
        self,
        datalayer: Datalayer | None = None,
        *,
        stream: bool = False,
        listed: "list[ListedObject] | None" = None,
    ) -> bool:
        """The sample (three windows) when it is missing, then the digest as every store records it."""
        layer = datalayer or Datalayer()
        if self.sample is None:
            size = self.measure_bytes(layer)
            self.sample = digests.sample_of(
                size,
                lambda start, length: layer.read_object_range(
                    self.bucket, self.key, start, length
                ),
            )
            self.save(update_fields=["sample"])
        if self.digest is not None:
            return True
        return super().record_digest(layer, stream=stream, listed=listed)

    def try_record_digest(
        self,
        datalayer: Datalayer | None = None,
        *,
        listed: "list[ListedObject] | None" = None,
    ) -> None:
        """As every store does it, and also when only the sample is missing."""
        if self.sample is not None:
            super().try_record_digest(datalayer, listed=listed)
            return
        try:
            self.record_digest(datalayer, listed=listed)
        except Exception:
            logger.warning(
                "BigFileStore %s was finished, but its digest could not be recorded; `digest_stores` will try again.",
                self.pk,
                exc_info=True,
            )

    def get_access_grant(self, datalayer: Datalayer) -> base_models.BigFileAccessGrant:
        """Return temporary credentials for reading the object."""
        self.refuse_unreadable()
        return self.grant_read_access(datalayer)

    def fill_info(self, datalayer: Datalayer | None = None) -> None:
        """Check the object is there and within its declared size, then mark the store populated.

        Measured here rather than beside the finish mutation because `fill_info` is the one
        point both entry paths reach: the `finish*Upload` mutations and the core create
        mutations, which call this directly. Strict -- see :meth:`measure_declared`.

        Raises:
            FileNotFoundError: If nothing was uploaded.
            ValueError: If the object is larger than its declared size.
        """
        layer = datalayer or Datalayer()
        self.path = self.build_store_path(layer)
        self.size_bytes = self.measure_declared(layer)
        self.populated = True
        self.save(update_fields=["path", "populated", "size_bytes"])
        self.try_record_digest(layer)


class MediaStore(DatalayerStore):
    """Media objects stored behind the S3-backed datalayer."""

    objects: models.Manager["MediaStore"]  # type: ignore[assignment]

    bucket_key: ClassVar[str] = "media"

    def grant_read_access(self, datalayer: Datalayer) -> base_models.MediaAccessGrant:
        """Return temporary credentials for reading this media object."""
        return datalayer.generate_media_access_grant(self)

    def get_access_grant(self, datalayer: Datalayer) -> base_models.MediaAccessGrant:
        """Return temporary credentials for reading the object."""
        self.refuse_unreadable()
        return self.grant_read_access(datalayer)

    def fill_info(self, datalayer: Datalayer | None = None) -> None:
        """Check the object is there and within its declared size, then mark the store populated.

        Measured here rather than beside the finish mutation because `fill_info` is the one
        point both entry paths reach: the `finish*Upload` mutations and the core create
        mutations, which call this directly. Strict -- see :meth:`measure_declared`.

        Raises:
            FileNotFoundError: If nothing was uploaded.
            ValueError: If the object is larger than its declared size.
        """
        layer = datalayer or Datalayer()
        self.path = self.build_store_path(layer)
        self.size_bytes = self.measure_declared(layer)
        self.populated = True
        self.save(update_fields=["path", "populated", "size_bytes"])
        self.try_record_digest(layer)

    def put_file(self, datalayer: Datalayer, file: "FileobjTypeDef") -> None:
        """Upload a file with the service credentials and finalize the store."""
        datalayer.put_file(
            self.bucket,
            self.key,
            file.read(),
            getattr(file, "content_type", "application/octet-stream"),
        )
        self.fill_info(datalayer)


class ZarrStore(DatalayerStore):
    """Zarr objects stored behind the S3-backed datalayer."""

    objects: models.Manager["ZarrStore"]  # type: ignore[assignment]

    bucket_key: ClassVar[str] = "zarr"

    # A zarr is a *directory* -- `zarr.json` plus a tree of chunk objects -- so its `key` is a
    # prefix and there is no single object at it. `DeleteObject` against a prefix succeeds with
    # a 204 having deleted nothing, which is why removing one needs list + batched delete.
    is_prefix: ClassVar[bool] = True

    shape = models.JSONField(
        null=True,
        blank=True,
        help_text="The shape of the Zarr array stored at this location.",
    )
    chunks = models.JSONField(
        null=True,
        blank=True,
        help_text="The effective inner chunk shape of the Zarr array — the unit a reader can decode. For sharded arrays this is the sharding codec's inner chunk shape, not the chunk grid's.",
    )
    shards = models.JSONField(
        null=True,
        blank=True,
        help_text="The shard (outer storage object) shape when the array uses zarr v3 sharding_indexed; null for unsharded arrays. When set, `chunks` holds the inner chunk shape.",
    )
    version = models.CharField(
        max_length=10,
        null=True,
        blank=True,
        help_text="The Zarr format version of the array stored at this location.",
    )
    dtype = models.CharField(
        max_length=255,
        null=True,
        blank=True,
        help_text="The dtype of the Zarr array stored at this location.",
    )
    dimension_names = models.JSONField(
        null=True,
        blank=True,
        help_text="The dimension names declared by the Zarr array.",
    )
    fill_value = models.JSONField(
        null=True, blank=True, help_text="The fill value declared by the Zarr array."
    )
    attributes = models.JSONField(
        null=True, blank=True, help_text="The user attributes stored in zarr.json."
    )
    storage_transformers = models.JSONField(
        null=True,
        blank=True,
        help_text="The storage transformers declared by the Zarr array.",
    )
    chunk_key_encoding = models.JSONField(
        null=True,
        blank=True,
        help_text="The chunk key encoding configuration for the Zarr array.",
    )
    codecs = models.JSONField(
        null=True,
        blank=True,
        help_text="The codec pipeline declared for the Zarr array.",
    )

    def grant_read_access(self, datalayer: Datalayer) -> base_models.ZarrAccessGrant:
        """Return temporary credentials for reading this Zarr prefix."""
        return datalayer.generate_zarr_access_grant(self)

    def get_access_grant(self, datalayer: Datalayer) -> base_models.ZarrAccessGrant:
        """Return temporary credentials for reading the object prefix."""
        self.refuse_unreadable()
        return self.grant_read_access(datalayer)

    def fill_info(self, datalayer: Datalayer | None = None) -> None:
        """Populate Zarr metadata and mark the store as ready.

        Raises:
            FileNotFoundError: If the Zarr metadata file cannot be retrieved.
            ValueError: If the Zarr metadata is invalid or unsupported.
        """
        layer = datalayer or Datalayer()
        self.path = self.build_store_path(layer)
        metadata = layer.get_zarr_metadata(self)
        self.shape = metadata.shape
        self.chunks = metadata.chunks
        self.shards = metadata.shards
        self.dtype = metadata.dtype
        self.dimension_names = metadata.dimension_names
        self.fill_value = metadata.fill_value
        self.attributes = metadata.attributes
        self.storage_transformers = metadata.storage_transformers
        self.chunk_key_encoding = metadata.chunk_key_encoding
        self.codecs = metadata.codecs
        self.version = metadata.version
        # Measured here rather than beside the finish mutation because `fill_info` is the
        # one point both entry paths reach: the `finish*Upload` mutations and the core
        # create mutations, which call this directly. Non-fatal, and it never overwrites a
        # recorded size with null -- see `measured_size`.
        listed = self.measured_listing(layer)
        if listed is not None:
            self.size_bytes = sum(item.size for item in listed)
        self.populated = True
        self.save(
            update_fields=[
                "path",
                "shape",
                "chunks",
                "shards",
                "dtype",
                "dimension_names",
                "fill_value",
                "attributes",
                "storage_transformers",
                "chunk_key_encoding",
                "codecs",
                "version",
                "populated",
                "size_bytes",
            ]
        )
        self.try_record_digest(layer, listed=listed)


class ParquetStore(DatalayerStore):
    """Parquet objects stored behind the S3-backed datalayer."""

    objects: models.Manager["ParquetStore"]  # type: ignore[assignment]

    bucket_key: ClassVar[str] = "parquet"

    columns = models.JSONField(
        null=True,
        blank=True,
        help_text=(
            "The file's own schema, as DESCRIBE reports it: one entry per column with `name`, `type` and `nullable`, in file order. "
            "Read off the parquet when the upload was finished, never declared -- a fact derived from the artifact cannot be declared wrong, "
            "which is what a column's dtype used to be. Null only for a store written before this field existed, or one whose bytes could not be described."
        ),
    )

    def grant_read_access(self, datalayer: Datalayer) -> base_models.ParquetAccessGrant:
        """Return temporary credentials for reading this parquet object."""
        return datalayer.generate_parquet_access_grant(self)

    def get_access_grant(self, datalayer: Datalayer) -> base_models.ParquetAccessGrant:
        """Return temporary credentials for reading the object."""
        self.refuse_unreadable()
        return self.grant_read_access(datalayer)

    def fill_info(self, datalayer: Datalayer | None = None) -> None:
        """Read the columns the file declares, and mark the store populated.

        This used to set two fields and learn nothing -- the only data store that came away from
        its own upload no wiser. The cost of that was paid one layer up: a caller had to declare
        every column's name and DuckDB type by hand, and `createTableDataset` never compared the
        types to anything, so the declaration could not be wrong and could not be right either.

        A DESCRIBE reads the footer, not the rows, and it happens here because *here* is the one
        moment the bytes are known to be reachable: the client has just finished writing them.
        That is why the check it replaces was opt-in ("the store may not be reachable at create
        time") and why this one needs no opt-out. If S3 is unreachable at this instant the finish
        raises and the client retries the finish -- the bytes are already up, so nothing is lost.
        The same bargain `ZarrStore` and `SparseStore` have always made.

        Raises:
            Exception: Whatever DuckDB raises when the object cannot be read or is not parquet.
        """
        layer = datalayer or Datalayer()
        self.path = self.build_store_path(layer)
        # Before the columns: a file the viewer cannot decode is not one to register, and the
        # codec is in the same footer the DESCRIBE reads.
        layer.refuse_unreadable_table(self)
        self.columns = [
            column.model_dump() for column in layer.get_parquet_schema(self)
        ]
        # Measured here rather than beside the finish mutation because `fill_info` is the
        # one point both entry paths reach: the `finish*Upload` mutations and the core
        # create mutations, which call this directly. Non-fatal, and it never overwrites a
        # recorded size with null -- see `measured_size`.
        measured = self.measured_size(datalayer)
        if measured is not None:
            self.size_bytes = measured
        self.populated = True
        self.save(update_fields=["path", "columns", "populated", "size_bytes"])
        self.try_record_digest(layer)


class FabriksStore(DatalayerStore):
    """A fabriks collection -- one octree of surfaces -- stored as a prefix of Parquet files.

    **One artifact, one store.** The writer names files inside its own tree, so the layout the
    format specifies is the layout on disk::

        <prefix>/fabriks.json
        <prefix>/catalog/cells.parquet
        <prefix>/catalog/objects.parquet
        <prefix>/level0/part-00000.parquet

    One grant covers the whole collection, and a reader can glob a level without being handed a
    list of store ids.

    ``level0`` rather than the Hive-style ``level=0`` this once was. Every name in the tree is
    spelled to be *signable*: a path component ends up inside a signed URL, and SigV4 canonicalises
    a request by percent-encoding the path against RFC 3986's unreserved set before signing. ``=``
    is a sub-delimiter, so one signer sends ``%3D`` and another leaves it bare -- two strings to
    sign for one object, and a ``SignatureDoesNotMatch`` that reads like a credentials problem. The
    server hands out a prefix-wide grant and lets the client sign, so this is the client's failure
    to hit; the layout is written down here because this is where the server states it.

    **It is self-describing, and that is the point.** ``fabriks.json`` states the grid and the
    encoding next to the bytes they describe, and :meth:`fill_info` reads them here rather than
    trusting a caller to retype them -- the same move ``ZarrStore`` makes with ``zarr.json``,
    for the same reason: a fact derived from the artifact cannot be declared wrong.

    The manifest is also the **completion marker**. A prefix has no atomic "upload finished"
    flag, so a half-written tree would otherwise register as a store and fail much later, on a
    reader. Writing the manifest last and refusing a store without one converts that into a
    refusal at registration.
    """

    objects: models.Manager["FabriksStore"]  # type: ignore[assignment]

    bucket_key: ClassVar[str] = "fabriks"

    # A fabriks store is a *directory*: a manifest, two catalogs and a tree of level partitions.
    # Same consequence as a zarr -- `DeleteObject` on the prefix would delete nothing and report
    # success, so removal needs list + batched delete.
    is_prefix: ClassVar[bool] = True

    spec_version = models.CharField(
        max_length=64,
        null=True,
        blank=True,
        help_text="The mesh format version declared by the store's manifest.",
    )
    grid = models.JSONField(
        null=True,
        blank=True,
        help_text="The octree grid declared by the manifest: cellSize (in voxels, ordered x/y/z), levels and sortKey.",
    )
    encoding = models.JSONField(
        null=True,
        blank=True,
        help_text="The geometry encoding declared by the manifest: how positions, normals and indices are packed and compressed.",
    )
    axes = models.JSONField(
        null=True,
        blank=True,
        help_text="The axis order the writer states it wrote, used to refuse a collection whose declared axes disagree with its geometry.",
    )
    counts = models.JSONField(
        null=True,
        blank=True,
        help_text="Object and per-level cell counts declared by the manifest. Convenience for budgeting; never authoritative.",
    )
    files = models.JSONField(
        null=True,
        blank=True,
        help_text="The file layout the manifest claims. A claim, not authority -- the prefix listing is what a check reads.",
    )

    def grant_read_access(self, datalayer: Datalayer) -> base_models.FabriksAccessGrant:
        """Return temporary credentials for reading this fabriks prefix."""
        return datalayer.generate_fabriks_access_grant(self)

    def get_access_grant(self, datalayer: Datalayer) -> base_models.FabriksAccessGrant:
        """Return temporary credentials for reading the object prefix."""
        self.refuse_unreadable()
        return self.grant_read_access(datalayer)

    def fill_info(self, datalayer: Datalayer | None = None) -> None:
        """Read the manifest, learn what it says, and mark the store populated.

        Raises:
            FileNotFoundError: If the manifest is missing -- which is also how an interrupted
                upload presents, and why it is refused rather than tolerated.
            ValueError: If the manifest is malformed or declares an unsupported version, or
                if the parts are compressed with a codec the scene viewer cannot decode.
        """
        layer = datalayer or Datalayer()
        self.path = self.build_store_path(layer)
        metadata = layer.get_fabriks_metadata(self)
        layer.refuse_unreadable_collection_parts(
            self.path, fabriks_format.cells_path_of(metadata.files), kind="mesh"
        )
        self.spec_version = metadata.spec_version
        self.grid = metadata.grid
        self.encoding = metadata.encoding
        self.axes = metadata.axes
        self.counts = metadata.counts
        self.files = metadata.files
        # Measured here rather than beside the finish mutation because `fill_info` is the
        # one point both entry paths reach: the `finish*Upload` mutations and the core
        # create mutations, which call this directly. Non-fatal, and it never overwrites a
        # recorded size with null -- see `measured_size`.
        listed = self.measured_listing(layer)
        if listed is not None:
            self.size_bytes = sum(item.size for item in listed)
        self.populated = True
        self.save(
            update_fields=[
                "path",
                "spec_version",
                "grid",
                "encoding",
                "axes",
                "counts",
                "files",
                "populated",
                "size_bytes",
            ]
        )
        self.try_record_digest(layer, listed=listed)


class KonnektionStore(DatalayerStore):
    """A konnektion collection -- one octree of node/edge networks -- stored as a prefix.

    The graph sibling of :class:`FabriksStore`, with the same shape and for the same reasons::

        <prefix>/konnektion.json
        <prefix>/catalog/cells.parquet
        <prefix>/catalog/objects.parquet
        <prefix>/level0/part-00000.parquet

    One grant covers the whole collection, and a reader can glob a level without being handed a
    list of store ids. ``level0`` rather than ``level=0`` for the signing reason its fabriks
    twin documents: ``=`` is a sub-delimiter, so one signer percent-encodes it and another does
    not, which is two strings to sign for one object.

    **It is self-describing, and that is the point.** ``konnektion.json`` states the grid and the
    encoding next to the bytes they describe, and :meth:`fill_info` reads them here rather than
    trusting a caller to retype them -- a fact derived from the artifact cannot be declared wrong.

    The manifest is also the **completion marker**: a prefix has no atomic "upload finished"
    flag, so a half-written tree would otherwise register and fail much later, on a reader.
    Writing the manifest last and refusing a store without one converts that into a refusal at
    registration.

    **What its encoding says that a mesh store's does not**, and what a reader must act on:
    ``edges`` gives the index arity, which is the only thing separating this geometry from a
    triangle list and produces no error when read wrongly; and ``pruning`` / ``simplification``
    say whether any level is a reduction of another, which for a traced arbor is usually
    ``NONE`` -- konnektion chooses its depth from the data and a single-level collection is the
    normal case rather than a degenerate one.
    """

    objects: models.Manager["KonnektionStore"]  # type: ignore[assignment]

    bucket_key: ClassVar[str] = "konnektion"

    # A konnektion store is a *directory*, like a fabriks store and a zarr: `DeleteObject` on
    # the prefix would delete nothing and report success, so removal needs list + batched delete.
    is_prefix: ClassVar[bool] = True

    spec_version = models.CharField(
        max_length=64,
        null=True,
        blank=True,
        help_text="The network format version declared by the store's manifest.",
    )
    grid = models.JSONField(
        null=True,
        blank=True,
        help_text="The octree grid declared by the manifest: cellSize (in voxels, ordered x/y/z), levels and sortKey.",
    )
    encoding = models.JSONField(
        null=True,
        blank=True,
        help_text="The geometry encoding declared by the manifest: how positions, edges, node ids, radii and ghosts are packed and compressed, and which coarsening operations each level ran.",
    )
    axes = models.JSONField(
        null=True,
        blank=True,
        help_text="The axis order the writer states it wrote, used to refuse a collection whose declared axes disagree with its geometry.",
    )
    counts = models.JSONField(
        null=True,
        blank=True,
        help_text="Object and per-level cell counts declared by the manifest. Convenience for budgeting; never authoritative.",
    )
    files = models.JSONField(
        null=True,
        blank=True,
        help_text="The file layout the manifest claims. A claim, not authority -- the prefix listing is what a check reads.",
    )
    attributes = models.JSONField(
        null=True,
        blank=True,
        help_text="The per-node value columns the manifest declares, each {name, encoding, semantics}. What a network layer's graph colorBys are validated against; null on a store filled before attributes existed, which reads the same as declaring none.",
    )

    def grant_read_access(
        self, datalayer: Datalayer
    ) -> base_models.KonnektionAccessGrant:
        """Return temporary credentials for reading this konnektion prefix."""
        return datalayer.generate_konnektion_access_grant(self)

    def get_access_grant(
        self, datalayer: Datalayer
    ) -> base_models.KonnektionAccessGrant:
        """Return temporary credentials for reading the object prefix."""
        self.refuse_unreadable()
        return self.grant_read_access(datalayer)

    def attribute_vocabulary(self) -> list[str]:
        """The per-node value names a graph colouring may use, `radius` included when carried.

        The single source both the options query and the mutation validate against -- the
        offered set and the accepted set stay one set because they are both this list. `radius`
        is not an attribute (it travels in `encoding.radii`) but it is a per-node value all the
        same, so it joins the vocabulary exactly when the encoding says the collection carries
        one.
        """
        attributes = self.attributes if isinstance(self.attributes, list) else []
        names = [
            str(entry["name"])
            for entry in attributes
            if isinstance(entry, dict) and "name" in entry
        ]
        if (
            isinstance(self.encoding, dict)
            and self.encoding.get("radii", "NONE") != "NONE"
        ):
            names.append("radius")
        return names

    def fill_info(self, datalayer: Datalayer | None = None) -> None:
        """Read the manifest, learn what it says, and mark the store populated.

        Raises:
            FileNotFoundError: If the manifest is missing -- which is also how an interrupted
                upload presents, and why it is refused rather than tolerated.
            ValueError: If the manifest is malformed or declares an unsupported version.
        """
        layer = datalayer or Datalayer()
        self.path = self.build_store_path(layer)
        metadata = layer.get_konnektion_metadata(self)
        layer.refuse_unreadable_collection_parts(
            self.path, konnektion_format.cells_path_of(metadata.files), kind="network"
        )
        self.spec_version = metadata.spec_version
        self.grid = metadata.grid
        self.encoding = metadata.encoding
        self.axes = metadata.axes
        self.counts = metadata.counts
        self.files = metadata.files
        self.attributes = metadata.attributes
        # Measured here rather than beside the finish mutation because `fill_info` is the
        # one point both entry paths reach: the `finish*Upload` mutations and the core
        # create mutations, which call this directly. Non-fatal, and it never overwrites a
        # recorded size with null -- see `measured_size`.
        listed = self.measured_listing(layer)
        if listed is not None:
            self.size_bytes = sum(item.size for item in listed)
        self.populated = True
        self.save(
            update_fields=[
                "path",
                "spec_version",
                "grid",
                "encoding",
                "axes",
                "counts",
                "files",
                "attributes",
                "populated",
                "size_bytes",
            ]
        )
        self.try_record_digest(layer, listed=listed)


class SparseStore(DatalayerStore):
    """A sparse matrix stored as a zarr *group* behind the S3-backed datalayer.

    A measurement matrix over two enumerations -- objects on one axis, features on the other --
    which at any real size is mostly zeros: a Visium HD run at 2 um is 0.12 % dense, so the same
    facts are ~1 GB stored sparse against 43.8 GB as a dense table of even its top 2 000
    features. Nothing about the shape is specific to transcriptomics; it is equally metabolites
    x cells, proteins x pixels, peaks x cells, or a connectome.

    **The format is anndata's**, deliberately: the group's attributes carry ``encoding-type``
    (``csr_matrix`` or ``csc_matrix``), ``encoding-version`` and ``shape``, and it holds three
    1-D arrays -- ``data``, ``indices``, ``indptr``. That is what scanpy, spatialdata,
    Seurat-via-h5ad and CELLxGENE already write, so a store round-trips to the rest of the field
    for free and the encoding is a fact read off the artifact rather than one a caller states.

    **Which axis ``indptr`` indexes is the whole content of the encoding**, and it decides which
    question the store answers in one contiguous read: ``csr_matrix`` over (objects, features)
    makes one object contiguous, ``csc_matrix`` makes one feature contiguous. Ask the other one
    and there is no range to read -- the wanted entries are one per slice across the whole
    ``indices`` array. Measured on the 16 um Visium HD matrix: one object is 2.2 ms from the
    object-major store and 1 777 ms from the feature-major one, having scanned 352 MB. A dataset
    that must answer both questions therefore holds two of these.

    **It lives in the zarr bucket**, because it *is* a zarr tree -- ``node_type: group``,
    ``zarr_format: 3``. A bucket of its own would need the mikro config, the MinIO bucket, a
    Caddy route in both site blocks and a `get_buckets()` entry in `arkitekt-server`, for no
    fact the zarr bucket does not already carry.

    Distinct from :class:`ZarrStore` all the same, and not a flag on it: ``get_zarr_metadata``
    refuses anything but ``node_type: "array"`` by name, and ``ZarrMetadata.node_type`` is typed
    ``Literal["array"]``. A group has no single shape, dtype or chunking to record -- it has
    three of each -- so the two describe genuinely different artifacts.
    """

    objects: models.Manager["SparseStore"]  # type: ignore[assignment]

    bucket_key: ClassVar[str] = "zarr"

    # Three arrays plus the group's own metadata: a prefix, exactly as a zarr array is.
    is_prefix: ClassVar[bool] = True

    spec = models.CharField(
        max_length=16,
        null=True,
        blank=True,
        help_text="The version of the `sporadik` block this store was accepted under. A spec selects how every byte in the prefix is read, so an unknown one is refused rather than guessed at",
    )
    shape = models.JSONField(
        null=True,
        blank=True,
        help_text="The shape of the matrix, as the root block declares it and every layout agrees. Two axes",
    )
    layouts = models.JSONField(
        null=True,
        blank=True,
        help_text=(
            "The stored layouts, one entry per `layouts/<encoding>` child: its path, `encoding`, `encoding-version`, `nnz`, `dtype` and the chunk length of each of `data`, "
            "`indices` and `indptr`. Everything that differs between layouts, and nothing that does not. The chunking is here because it decides the read cost: `indptr` names "
            "exactly which bytes a lookup wants and a chunk is the granularity at which they can be fetched, so the two have to agree -- measured on a 16 um matrix, one slice "
            "costs 0.95 ms at 32 768-element chunks and 23.55 ms at 4 Mi ones, the same bytes a hundred times over-read"
        ),
    )

    def grant_read_access(self, datalayer: Datalayer) -> base_models.SparseAccessGrant:
        """Return temporary credentials for reading this sparse prefix."""
        return datalayer.generate_sparse_access_grant(self)

    def get_access_grant(self, datalayer: Datalayer) -> base_models.SparseAccessGrant:
        """Return temporary credentials for reading the object prefix."""
        self.refuse_unreadable()
        return self.grant_read_access(datalayer)

    def fill_info(self, datalayer: Datalayer | None = None) -> None:
        """Read what the group says about itself, and mark the store populated.

        The refusals are the point. A prefix has no atomic "upload finished" flag, so a group
        missing its ``encoding-type``, missing one of its three arrays, or carrying an
        ``indptr`` whose length disagrees with the declared shape is exactly the shape an
        interrupted upload takes. Catching it here turns a much later failure in a reader into
        a refusal at registration -- the same move ``FabriksStore`` makes with its manifest.

        And unlike the earlier version of this store, it is **not** weaker than the fabriks
        check any more. The writer lands the root block last, in one object, after every chunk;
        a prefix without it is an upload that died. That matters more than it sounds: zarr
        writes an array's ``zarr.json`` ahead of its chunks and substitutes the fill value for a
        chunk it cannot fetch, so a torn prefix used to pass every check here, report the right
        ``nnz``, and hand a reader back the right *number* of values, every one of them zero.

        Raises:
            FileNotFoundError: If the group's metadata is missing.
            ValueError: If it is malformed, or the arrays contradict what it declares.
        """
        layer = datalayer or Datalayer()
        self.path = self.build_store_path(layer)
        metadata = layer.get_sparse_metadata(self)
        self.spec = metadata.spec
        self.shape = metadata.shape
        self.layouts = [layout.model_dump() for layout in metadata.layouts]
        # Measured here rather than beside the finish mutation because `fill_info` is the
        # one point both entry paths reach: the `finish*Upload` mutations and the core
        # create mutations, which call this directly. Non-fatal, and it never overwrites a
        # recorded size with null -- see `measured_size`.
        listed = self.measured_listing(layer)
        if listed is not None:
            self.size_bytes = sum(item.size for item in listed)
        self.populated = True
        self.save(
            update_fields=[
                "path",
                "spec",
                "shape",
                "layouts",
                "populated",
                "size_bytes",
            ]
        )
        self.try_record_digest(layer, listed=listed)

    @property
    def encodings(self) -> list[str]:
        """The encodings this store holds, in the order the block named them."""
        return [str(layout.get("encoding")) for layout in (self.layouts or [])]

    def layout_indexing(self, axis: int) -> dict[str, object] | None:
        """The layout whose one contiguous read selects along ``axis``, if this store has it.

        The question every surface asks before offering itself: a colouring needs the layout
        indexing the *feature* axis, a per-object lookup the one indexing the *object* axis, and
        a store holding only one of them offers only one of those capabilities. Asking for the
        other is not slow, it is a scan of everything.

        The axis is derived from each layout's own encoding and never stored beside it -- two
        statements of one fact are two things to drift.
        """
        for layout in self.layouts or []:
            if SPARSE_INDEXED_AXIS.get(str(layout.get("encoding"))) == axis:
                return layout
        return None


class KulisseStore(DatalayerStore):
    """A kulisse model: a device or scene model as one self-contained binary glTF.

    **One file, self-describing**, the single-object sibling of :class:`FabriksStore`. The
    format (``KULISSE.md`` in the kulisse package) is a GLB 2.0 with everything in its binary
    chunk and an optional joint table in ``extras.arkitekt``; :meth:`fill_info` reads it with the
    datalayer's own reader (:mod:`arkitekt_datalayer.kulisse`) and records what it says, so
    nothing about the model is ever declared by a caller.

    It reads by range: the header, the JSON chunk and the binary chunk's header, a few kilobytes
    whatever the model's size. Only the reference -- the SHA-256 of the exact bytes, what a blok
    names as ``for_model`` -- reads every byte, streamed.
    """

    objects: models.Manager["KulisseStore"]  # type: ignore[assignment]

    bucket_key: ClassVar[str] = "kulisse"

    ref = models.CharField(
        max_length=71,
        null=True,
        blank=True,
        db_index=True,
        help_text="`sha256:` and the hex digest of the model's exact bytes: what a blok decorating the model names as `for_model`.",
    )
    spec_version = models.CharField(
        max_length=16,
        null=True,
        blank=True,
        help_text="The glTF version the model declares (`asset.version`).",
    )
    generator = models.CharField(
        max_length=255,
        null=True,
        blank=True,
        help_text="The tool that wrote the model, as it says (`asset.generator`).",
    )
    bounds = models.JSONField(
        null=True,
        blank=True,
        help_text="The box the default scene occupies, `{min: [x, y, z], max: [x, y, z]}` in the model's own coordinates, read from its accessor bounds through every node transform. Null when nothing declares a box.",
    )
    stats = models.JSONField(
        null=True,
        blank=True,
        help_text="What the model contains: `{nodes, triangles, textures, animations}`, counted from its JSON.",
    )
    nodes = models.JSONField(
        null=True,
        blank=True,
        help_text="The named nodes a blok can address (`for_node`, a joint's `node`), sorted.",
    )
    joints = models.JSONField(
        null=True,
        blank=True,
        help_text="The joint table of `extras.arkitekt` (name, node, type, axis, limit, mimic), empty for a rigid model.",
    )
    extensions_used = models.JSONField(
        null=True, blank=True, help_text="The glTF extensions the model uses."
    )
    warnings = models.JSONField(
        null=True,
        blank=True,
        help_text="What the reader noticed but did not refuse: repeated or unconventional node names, extensions viewers ignore.",
    )

    def grant_read_access(self, datalayer: Datalayer) -> base_models.KulisseAccessGrant:
        """Return temporary credentials for reading this model."""
        return datalayer.generate_kulisse_access_grant(self)

    def get_access_grant(self, datalayer: Datalayer) -> base_models.KulisseAccessGrant:
        """Return temporary credentials for reading the object."""
        self.refuse_unreadable()
        return self.grant_read_access(datalayer)

    def fill_info(self, datalayer: Datalayer | None = None) -> None:
        """Read and check the model, record what it says, and mark the store populated.

        Raises:
            KulisseRefused: If the object is not a model this server registers -- not a GLB,
                truncated, not self-contained, a broken joint table, or over the policy.
            FileNotFoundError: If nothing was uploaded.
        """
        layer = datalayer or Datalayer()
        self.path = self.build_store_path(layer)
        size = self.measure_declared(layer)
        manifest = layer.read_kulisse_model(self, size)
        self.ref = layer.object_sha256(self.bucket, self.key)
        self.spec_version = manifest.spec_version
        self.generator = manifest.generator
        self.bounds = manifest.bounds
        self.stats = manifest.stats
        self.nodes = manifest.nodes
        self.joints = manifest.joints
        self.extensions_used = manifest.extensions_used
        self.warnings = manifest.warnings
        self.size_bytes = size
        self.populated = True
        self.save(
            update_fields=[
                "path",
                "ref",
                "spec_version",
                "generator",
                "bounds",
                "stats",
                "nodes",
                "joints",
                "extensions_used",
                "warnings",
                "size_bytes",
                "populated",
            ]
        )
        self.try_record_digest(layer)


class ObjectManifest(models.Model):
    """The objects a store's digest was taken over, each with its digest. Read only for an export or a check, never with the store."""

    store = models.OneToOneField(
        DatalayerStore,
        on_delete=models.CASCADE,
        primary_key=True,
        related_name="object_manifest",
    )
    entries = models.BinaryField(
        help_text='zlib over `<key>\\t<size>\\t<etag>\\t<digest>` lines in key order (`digest.encode_manifest`); keys are below the store\'s key, `""` for a single object'
    )
    entry_count = models.PositiveIntegerField(help_text="How many objects")

    def decoded(self) -> list[digests.ManifestEntry]:
        """The entries, in key order."""
        return digests.decode_manifest(bytes(self.entries))


class StoreKindDescriptor(ForwardManyToOneDescriptor):
    """A forward FK to the base `DatalayerStore` that hands the store back as its kind (prefetches too)."""

    def get_queryset(self, **hints: Any) -> models.QuerySet:  # noqa: ANN401 -- Django's hints
        return DatalayerStore.objects.db_manager(hints=hints).all()


def store_fks_as_kinds() -> None:
    """Make every forward FK to the base `DatalayerStore`, in any installed app, hand back the kind."""
    from django.apps import apps

    for model in apps.get_models():
        for field in model._meta.concrete_fields:  # type: ignore[attr-defined]
            if (
                field.is_relation
                and field.related_model is DatalayerStore
                and not field.remote_field.parent_link
            ):
                setattr(model, field.name, StoreKindDescriptor(field))
