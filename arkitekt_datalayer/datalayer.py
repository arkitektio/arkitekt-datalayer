import datetime
import hashlib
import json
import logging
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, TypeVar, cast

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from pydantic import AliasChoices, BaseModel, ByteSize, ConfigDict, Field

from arkitekt_datalayer import base_models, codecs
from arkitekt_datalayer import fabriks as fabriks_format
from arkitekt_datalayer import konnektion as konnektion_format
from arkitekt_datalayer import kulisse as kulisse_format
from arkitekt_datalayer import quota as quota_module
from arkitekt_datalayer import tiers as tier_module
from arkitekt_datalayer.configuration import KulissePolicySettings
from arkitekt_datalayer.digest import CompositeHasher, part_size_for

#: How many HEADs a digest sends at once. boto3 spends ~1 ms of Python per call, so more
#: threads mostly wait on the GIL.
HEAD_CONCURRENCY = 32

if TYPE_CHECKING:
    from authentikate.models import User
    from types_boto3_s3.type_defs import (
        DeleteTypeDef,
        LifecycleRuleTypeDef,
        LifecycleRuleUnionTypeDef,
        ObjectIdentifierTypeDef,
    )
    from types_boto3_sts.type_defs import AssumeRoleRequestTypeDef

    from arkitekt_datalayer import models

logger = logging.getLogger(__name__)


AccessGrant = base_models.AccessGrant
StoreModel = TypeVar("StoreModel", bound="models.DatalayerStore")


@dataclass(frozen=True)
class ListedObject:
    """An object as a listing reports it. ``key`` is below the store's key."""

    key: str
    size: int
    etag: str
    last_modified: datetime.datetime


@dataclass(frozen=True)
class ObjectHead:
    """What a HEAD says about an object: the SHA-256 the store verified, if any."""

    checksum_sha256: str | None
    size: int
    last_modified: datetime.datetime


#: STS refuses a shorter session, and a refused `AssumeRole` used to fall through to the
#: service's permanent key -- so a caller asking for five minutes silently got forever.
#: Clamping here keeps `expires_in` a preference rather than a way out.
MIN_SESSION_DURATION_SECONDS = 900

#: The other end of the same clamp. `expires_in` reaches this from a GraphQL input, so a
#: caller must not be able to pick a duration STS will reject -- refusing at both ends is a
#: bound, refusing at one is a way to turn a grant into an error.
MAX_SESSION_DURATION_SECONDS = 43200


# Context variable for the datalayer instance
datalayer: ContextVar["Datalayer"] = ContextVar("datalayer")


class BucketConfig(BaseModel):
    """Resolved bucket configuration for one datalayer store type."""

    bucket: str = Field(..., validation_alias=AliasChoices("PATH", "path"))
    subpath: str | None = Field(
        None, validation_alias=AliasChoices("SUBPATH", "subpath")
    )
    default_max_bytes: ByteSize = Field(
        ByteSize(100 * 1024 * 1024),
        validation_alias=AliasChoices("DEFAULT_MAX_BYTES", "default_max_bytes"),
    )

    model_config = ConfigDict(populate_by_name=True)


class DatalayerConfig(BaseModel):
    """Runtime configuration loaded from ``settings.DATALAYER``."""

    role_arn: str | None = Field(
        None, validation_alias=AliasChoices("ROLE_ARN", "role_arn")
    )
    external_id: str | None = Field(
        None, validation_alias=AliasChoices("EXTERNAL_ID", "external_id")
    )
    session_duration_seconds: int = Field(
        3600,
        validation_alias=AliasChoices(
            "SESSION_DURATION_SECONDS", "session_duration_seconds"
        ),
    )
    allow_unscoped_fallback: bool = Field(
        False,
        validation_alias=AliasChoices(
            "ALLOW_UNSCOPED_FALLBACK", "allow_unscoped_fallback"
        ),
        description="Hand out this service's own permanent credentials when no scoped session can be issued. Development only -- it makes every grant unlimited in scope and lifetime.",
    )
    access_key: str | None = Field(
        None,
        validation_alias=AliasChoices(
            "AWS_ACCESS_KEY_ID", "aws_access_key_id", "access_key"
        ),
    )
    secret_key: str | None = Field(
        None,
        validation_alias=AliasChoices(
            "AWS_SECRET_ACCESS_KEY", "aws_secret_access_key", "secret_key"
        ),
    )
    session_token: str | None = Field(
        None,
        validation_alias=AliasChoices(
            "AWS_SESSION_TOKEN", "aws_session_token", "session_token"
        ),
    )
    host: str | None = Field(
        None,
        validation_alias=AliasChoices(
            "AWS_S3_ENDPOINT_URL", "aws_s3_endpoint_url", "host"
        ),
    )
    region: str = Field(
        "us-east-1",
        validation_alias=AliasChoices(
            "AWS_S3_REGION_NAME", "aws_s3_region_name", "region"
        ),
    )
    port: int | None = Field(
        None, validation_alias=AliasChoices("AWS_S3_PORT", "aws_s3_port", "port")
    )
    protocol: str = Field(
        "https",
        validation_alias=AliasChoices(
            "AWS_S3_URL_PROTOCOL", "aws_s3_url_protocol", "protocol"
        ),
    )

    bigfile: BucketConfig | None = None
    media: BucketConfig | None = None
    zarr: BucketConfig | None = None
    parquet: BucketConfig | None = None
    fabriks: BucketConfig | None = None
    konnektion: BucketConfig | None = None
    kulisse: BucketConfig | None = None
    kulisse_policy: KulissePolicySettings = Field(
        default_factory=KulissePolicySettings,
        validation_alias=AliasChoices("KULISSE_POLICY", "kulisse_policy"),
    )

    session_name: str = Field(
        "datalayer",
        validation_alias=AliasChoices("SESSION_NAME", "session_name"),
        description="Prefix of every STS session this service assumes (`<session_name>-<action>-<id>`), so an object store's audit log names the service that minted a credential.",
    )
    store_grace_days: int = Field(
        7,
        validation_alias=AliasChoices("STORE_GRACE_DAYS", "store_grace_days"),
        description="How long an orphaned store is kept before `purge_orphaned_stores` deletes its bytes. Long enough that an accidental delete is noticed and recoverable.",
    )
    tiers: tier_module.TierPlacements = Field(
        default_factory=tier_module.TierPlacements,
        validation_alias=AliasChoices("TIERS", "tiers"),
        description="What each storage tier is on this object store. A tier left unset is only recorded.",
    )

    abandoned_upload_grace_seconds: int = Field(
        3600,
        validation_alias=AliasChoices(
            "ABANDONED_UPLOAD_GRACE_SECONDS", "abandoned_upload_grace_seconds"
        ),
        description="How long past its last grant's expiry an unfinished upload may still be finished. After that it is abandoned: finish and refresh refuse it, and `purge_orphaned_stores` deletes it.",
    )
    max_upload_seconds: int = Field(
        86400,
        validation_alias=AliasChoices("MAX_UPLOAD_SECONDS", "max_upload_seconds"),
        description="How long one upload may run, refreshes included, counted from its first grant. A refresh never extends an upload past this.",
    )

    upload_roles: list[str] = Field(
        default_factory=list,
        validation_alias=AliasChoices("UPLOAD_ROLES", "upload_roles"),
        description="The service's roles allowed to request upload grants; any one of them is enough. Empty: the role the service writes with (its `<service>_editor`).",
    )
    quotas: quota_module.QuotaConfig = Field(
        default_factory=quota_module.QuotaConfig,
        validation_alias=AliasChoices("QUOTAS", "quotas"),
    )

    model_config = ConfigDict(populate_by_name=True)

    @property
    def endpoint_url(self) -> str | None:
        """Construct the full endpoint URL if host and port are provided."""
        if not self.host:
            return None
        if self.port is None:
            return f"{self.protocol}://{self.host}"
        return f"{self.protocol}://{self.host}:{self.port}"


class Datalayer:
    """Generate temporary S3 grants and manage datalayer-backed stores."""

    def __init__(self) -> None:
        """Initialize storage clients.

        The datalayer reads all connection and bucket configuration from
        ``settings.DATALAYER``.
        """
        self.config = load_config()

        client_kwargs = {
            "aws_access_key_id": self.config.access_key,
            "aws_secret_access_key": self.config.secret_key,
            "endpoint_url": self.config.endpoint_url,
            "region_name": self.config.region,
            # Enough connections for the HEADs a digest sends in parallel (`HEAD_CONCURRENCY`).
            "config": Config(
                signature_version="s3v4", max_pool_connections=HEAD_CONCURRENCY
            ),
        }
        if self.config.session_token:
            client_kwargs["aws_session_token"] = self.config.session_token

        self._s3 = boto3.client("s3", **client_kwargs)
        self._sts = boto3.client("sts", **client_kwargs)

    def get_bucket_config(self, bucket_key: str) -> BucketConfig:
        """Return bucket configuration for a known datalayer store.

        Args:
            bucket_key: Logical store type such as ``media`` or ``zarr``.

        Returns:
            The resolved bucket configuration.

        Raises:
            ValueError: If the bucket key is not configured.
        """
        conf = getattr(self.config, bucket_key, None)
        if conf is not None:
            return conf

        else:
            raise ValueError(
                f"The datalayer bucket '{bucket_key}' is not configured for this service, so it cannot store or grant anything there. Set `datalayer.{bucket_key}` in its config."
            )

    def build_object_key(self, bucket_key: str, object_path: str) -> str:
        """Build the concrete S3 key for a logical object path.

        Args:
            bucket_key: Logical datalayer store type.
            object_path: Store-relative object key or prefix.

        Returns:
            The S3 object key including any configured bucket subpath.
        """
        conf = self.get_bucket_config(bucket_key)
        if conf.subpath:
            return f"{conf.subpath.rstrip('/')}/{object_path.lstrip('/')}"
        return object_path.lstrip("/")

    def build_store_path(self, bucket_key: str, object_path: str) -> str:
        """Build the canonical S3 URI stored in the database.

        Args:
            bucket_key: Logical datalayer store type.
            object_path: Store-relative object key or prefix.

        Returns:
            A canonical ``s3://`` URI.
        """
        conf = self.get_bucket_config(bucket_key)
        return f"s3://{conf.bucket}/{self.build_object_key(bucket_key, object_path)}"

    def _parse_s3_path(self, path: str) -> tuple[str, str]:
        """Parse a canonical S3 URI into bucket and key parts.

        Args:
            path: Canonical ``s3://`` URI.

        Returns:
            The bucket name and object key prefix.

        Raises:
            ValueError: If the path is not a valid ``s3://`` URI.
        """
        if not path.startswith("s3://"):
            raise ValueError(f"Invalid S3 path: {path}")

        bucket_name, key = path.removeprefix("s3://").split("/", 1)
        return bucket_name, key

    def read_media_range(
        self, store: "models.MediaStore", start: int, length: int
    ) -> bytes:
        """Read ``length`` bytes of a media object from ``start``, without fetching the rest.

        For readers that only need a file's header -- a binary glTF's JSON chunk is a few
        kilobytes in front of megabytes of buffers. Fewer bytes come back when the object ends
        first.

        Raises:
            FileNotFoundError: If the object is missing.
        """
        path = store.path or self.build_store_path("media", store.key)
        bucket_name, key = self._parse_s3_path(path)
        try:
            response = self._s3.get_object(
                Bucket=bucket_name, Key=key, Range=f"bytes={start}-{start + length - 1}"
            )
        except Exception as exc:
            raise FileNotFoundError(
                f"No media object at s3://{bucket_name}/{key}, so there is nothing to read. Finish the upload before registering what it holds."
            ) from exc
        return response["Body"].read()

    def _new_key(self, organization_id: int) -> str:
        """Generate a new storage key under its organization's segment.

        ``<organization segment>/<uuid4 hex>``: unguessable within the organization, and every
        store of one organization shares a prefix -- which is what lets a general read grant be
        scoped to the caller's organization (:meth:`organization_prefix`) instead of a bucket.

        Returns:
            A fresh key suitable for store creation.
        """
        return f"{self.organization_segment(organization_id)}/{uuid.uuid4().hex}"

    def organization_segment(self, organization_id: int) -> str:
        """The key segment of one organization in this service: ``<session_name>/<digest>``.

        Not the organization's local primary key. Physical buckets are shared between services
        (one media bucket serves several), and a local id names different tenants in different
        services -- organization 1 here is not organization 1 next door -- so an id-keyed prefix
        would let one service's general grant read another tenant's stores. The organization's
        ``identifier`` (``<issuer>#<org>``) is the same tenant everywhere; its digest makes it a
        key-safe segment, and the service's ``session_name`` keeps services apart inside a bucket.
        """
        from authentikate.models import Organization

        identifier = Organization.objects.values_list("identifier", flat=True).get(
            id=organization_id
        )
        return f"{self.config.session_name}/{hashlib.sha256(identifier.encode()).hexdigest()[:32]}"

    def _upload_deadline(
        self, started: datetime.datetime | None = None, ttl: int | None = None
    ) -> datetime.datetime:
        """Until when an upload may be written and finished: its grant's expiry plus the grace.

        Never past ``max_upload_seconds`` after the upload ``started`` (its store's
        ``created_at``), so refreshing cannot keep an unfinished store -- and its unreserved
        bytes -- alive forever.
        """
        now = timezone.now()
        deadline = now + datetime.timedelta(
            seconds=(ttl or self._session_duration())
            + self.config.abandoned_upload_grace_seconds
        )
        cap = (started or now) + datetime.timedelta(
            seconds=self.config.max_upload_seconds
            + self.config.abandoned_upload_grace_seconds
        )
        return min(deadline, cap)

    def organization_prefix(self, bucket_key: str, organization_id: int) -> str:
        """The object prefix every store of one organization lives under, in one logical bucket."""
        return self.build_object_key(
            bucket_key, self.organization_segment(organization_id)
        )

    def _session_duration(self, expires_in: int | None = None) -> int:
        """Resolve a credential lifetime.

        Args:
            expires_in: Optional explicit duration override in seconds.

        Returns:
            The requested duration or the configured default, clamped to what STS accepts.
        """
        requested = expires_in or self.config.session_duration_seconds
        return min(
            max(requested, MIN_SESSION_DURATION_SECONDS), MAX_SESSION_DURATION_SECONDS
        )

    def resolve_quota(
        self, organization_id: int, user: "User | None"
    ) -> quota_module.Quota:
        """The configured quota for ``user`` acting in the organization. See :mod:`arkitekt_datalayer.quota`."""
        from authentikate.models import Organization

        identifier = Organization.objects.values_list("identifier", flat=True).get(
            id=organization_id
        )
        return quota_module.resolve_quota(
            self.config.quotas, identifier, user.sub if user is not None else None
        )

    def _admit_upload(
        self,
        bucket_key: str,
        organization_id: int,
        user: "User | None",
        declared: int | None,
    ) -> int:
        """Check a new upload against the quota, and return the byte budget its grant advertises.

        Raises :class:`~arkitekt_datalayer.quota.QuotaExceeded` when the organization or the user is
        over quota, or the declared size is over the per-upload limit. The budget is the
        declared size if there is one, else the per-upload quota, else the bucket default.
        """
        from authentikate.models import Organization

        # Serialize grants per organization: the check reads usage and the caller then creates
        # the store, so two concurrent requests would both see the same usage and both pass.
        # The caller runs inside `transaction.atomic`, which holds this row lock until the store
        # exists -- and rolls the store back if the STS call after it fails.
        list(
            Organization.objects.select_for_update()
            .filter(id=organization_id)
            .values_list("id", flat=True)
        )
        quota = self.resolve_quota(organization_id, user)
        quota_module.check_upload(quota, organization_id, user, declared)
        if declared:
            return declared
        if quota.max_upload_bytes is not None:
            return quota.max_upload_bytes
        return int(self.get_bucket_config(bucket_key).default_max_bytes)

    def get_fabriks_metadata(
        self, store: "models.FabriksStore"
    ) -> base_models.FabriksMetadata:
        """Read a fabriks store's manifest.

        One GET of one small object, at registration only -- the same shape as
        :meth:`get_zarr_metadata` and for the same reason: the artifact describes itself, so
        the server reads rather than asks.

        The parsing lives in :mod:`arkitekt_datalayer.fabriks`, which reads the wire format with `json`
        and no dependency on the `fabriks` package that writes it. See that module for why the
        server is a second implementation of the format rather than a user of the first.

        Args:
            store: Fabriks store whose prefix should be inspected.

        Returns:
            The parsed manifest.

        Raises:
            FileNotFoundError: If ``fabriks.json`` is missing.
            ValueError: If the manifest is malformed or its version unsupported.
        """
        path = store.path or self.build_store_path("fabriks", store.key)
        bucket_name, prefix = self._parse_s3_path(path)
        manifest_key = prefix.rstrip("/") + "/" + fabriks_format.MANIFEST_NAME
        location = f"s3://{bucket_name}/{manifest_key}"

        logger.debug(
            "Fetching fabriks manifest from bucket '%s' with key '%s'",
            bucket_name,
            manifest_key,
        )
        try:
            manifest_file = self._s3.get_object(Bucket=bucket_name, Key=manifest_key)
        except Exception as exc:
            # A missing manifest is the ordinary shape of an interrupted upload, because the
            # writer lands it last. Naming that is more useful than "not found".
            raise FileNotFoundError(
                f"No `{fabriks_format.MANIFEST_NAME}` at {location}, so this prefix is not a readable fabriks store. A writer uploads the manifest last, so an interrupted run leaves exactly this."
            ) from exc

        manifest = fabriks_format.parse_manifest(
            manifest_file["Body"].read(), where=f"The fabriks manifest at {location}"
        )

        return base_models.FabriksMetadata(
            spec_version=manifest.spec_version,
            grid=manifest.grid,
            encoding=manifest.encoding,
            axes=manifest.axes,
            counts=manifest.counts,
            files=manifest.files,
        )

    def parquet_source(self, store: "models.ParquetStore") -> str:
        """The ``s3://`` URL DuckDB reads a parquet store through."""
        return f"s3://{self.get_bucket_config('parquet').bucket}/{self.build_object_key('parquet', store.key)}"

    def parquet_codecs_of(self, location: str) -> set[str]:
        """Every compression codec named in a Parquet's footer, read **without the rows**.

        Parquet records compression per *column chunk*, not per file, so ``parquet_metadata()``
        is asked for all of them rather than one. Footer only, through the same S3-configured
        DuckDB :meth:`get_parquet_schema` uses -- no pyarrow, which the server does not have.

        Args:
            location: An ``s3://`` URL, or a local path in a test.

        Returns:
            The distinct codec names, upper-cased as DuckDB spells them.
        """
        from arkitekt_datalayer.duck import get_current_duck

        # Bound to a name for the reason `get_parquet_schema` states: the relation's connection
        # must outlive the expression that built it.
        duck = get_current_duck()
        rows = duck.sql(
            "SELECT DISTINCT compression FROM parquet_metadata($location);",
            params={"location": location},
        ).fetchall()
        return {str(row[0]).upper() for row in rows}

    def refuse_unreadable_table(self, store: "models.ParquetStore") -> None:
        """Refuse a table whose codec the table viewer cannot decode. See :mod:`arkitekt_datalayer.codecs`."""
        location = self.parquet_source(store)
        codecs.refuse_unreadable_codecs(
            self.parquet_codecs_of(location),
            codecs.TABLE_CODECS,
            where=f"The parquet at {location}",
            reader=codecs.TABLE_READER,
        )

    def refuse_unreadable_collection_parts(
        self, store_path: str, part: str, *, kind: str
    ) -> None:
        """Refuse a collection whose parts the scene viewer cannot decode. See :mod:`arkitekt_datalayer.codecs`.

        One footer read of one part: a writer uses one codec for every file in the prefix, so the
        cell catalog answers for all of them.

        Args:
            store_path: The store's ``s3://bucket/prefix``.
            part: The part's path inside the prefix, as the manifest names it.
            kind: ``"mesh"`` or ``"network"``, for the message.
        """
        bucket_name, prefix = self._parse_s3_path(store_path)
        location = f"s3://{bucket_name}/{prefix.rstrip('/')}/{part}"
        codecs.refuse_unreadable_codecs(
            self.parquet_codecs_of(location),
            codecs.PART_CODECS,
            where=f"The {kind} collection at {store_path} (its part {part})",
            reader=codecs.PART_READER,
        )

    def get_parquet_schema(
        self, store: "models.ParquetStore"
    ) -> list[base_models.ParquetColumn]:
        """Read the columns a parquet file declares, in file order.

        A ``DESCRIBE`` and nothing else: it reads the footer's schema, never a row. That is the
        same line :meth:`get_zarr_metadata` and :meth:`get_sparse_metadata` hold -- registration
        asks a store what it is, and asks nothing about what it contains. A picker that wanted a
        column's distinct values was refused here for exactly that reason; the client already
        holds an access grant and can scan it locally at its own expense.

        Args:
            store: Parquet store whose file should be described.

        Returns:
            One entry per column, carrying the name and the DuckDB type the file declares.
        """
        # Deferred: duckdb is a heavy import and only the parquet path needs it.
        from arkitekt_datalayer.duck import get_current_duck

        # Bound to a name, not inlined. `sql()` returns a lazy relation; a `get_current_duck()`
        # whose only reference is the temporary in that expression is collected as soon as the
        # relation is built, taking its duckdb connection with it, and `fetchall` then raises
        # "Connection has already been closed". Measured against 24 live stores.
        duck = get_current_duck()
        rows = duck.sql(
            "DESCRIBE SELECT * FROM read_parquet($location);",
            params={"location": self.parquet_source(store)},
        ).fetchall()
        return [
            base_models.ParquetColumn(
                name=row[0], type=row[1], nullable=str(row[2]).upper() == "YES"
            )
            for row in rows
        ]

    def get_sparse_metadata(
        self, store: "models.SparseStore"
    ) -> base_models.SparseMetadata:
        """Read what a sporadik store states about itself: its block, and every layout it names.

        The GET half. Every rule lives in :mod:`arkitekt_datalayer.sporadik`, which parses the wire format
        with `json` and nothing else -- the same split :meth:`get_fabriks_metadata` makes, and for
        the same reason: the rules are the interesting part and are worth testing without a bucket
        behind them, while fetching a handful of small objects is not.

        A handful of small GETs at registration only: the root's ``zarr.json`` for the block, then
        per layout its own plus one per array. Nothing here opens a chunk.

        Args:
            store: Sparse store whose prefix should be inspected.

        Returns:
            The parsed store metadata: the spec, the shape, and one entry per layout.

        Raises:
            FileNotFoundError: If an object the block names is missing.
            ValueError: If the prefix contradicts what the block declares.
        """
        from arkitekt_datalayer import sporadik

        path = store.path or self.build_store_path("zarr", store.key)
        bucket_name, prefix = self._parse_s3_path(path)
        root = prefix.rstrip("/")

        def fetch(suffix: str) -> bytes:
            key = f"{root}/{suffix}zarr.json" if suffix else f"{root}/zarr.json"
            try:
                return self._s3.get_object(Bucket=bucket_name, Key=key)["Body"].read()
            except Exception as exc:
                raise FileNotFoundError(
                    f"No zarr metadata at s3://{bucket_name}/{key}, so this prefix is not a readable sporadik store. A store is a group carrying a `{sporadik.BLOCK_KEY}` block and holding its layouts under `{sporadik.LAYOUTS_GROUP}/`; an interrupted upload leaves exactly this."
                ) from exc

        where = f"s3://{bucket_name}/{root}"
        reading = sporadik.parse_root(fetch(""), where=where)

        # The block is fully checked by `parse_root` before a single layout object is fetched: an
        # entry naming an axis the array does not have is wrong whatever is behind it, and four GETs
        # is a lot to spend learning nothing.
        layouts = [
            base_models.SparseLayoutMetadata(
                **vars(
                    sporadik.parse_layout(
                        entry,
                        {
                            "": fetch(f"{entry.path}/"),
                            **{
                                name: fetch(f"{entry.path}/{name}/")
                                for name in sporadik.ARRAYS
                            },
                        },
                        reading.shape,
                        where=where,
                    )
                )
            )
            for entry in reading.entries
        ]

        return base_models.SparseMetadata(
            spec=reading.spec, shape=reading.shape, layouts=layouts
        )

    def get_zarr_metadata(self, store: "models.ZarrStore") -> base_models.ZarrMetadata:
        """Retrieve structured metadata for a Zarr store.

        Args:
            store: Zarr store whose object prefix should be inspected.

        Returns:
            Parsed Zarr metadata for the discovered array.

        Raises:
            FileNotFoundError: If the Zarr v3 metadata file is missing.
            ValueError: If the discovered metadata is malformed.
        """
        path = store.path or self.build_store_path("zarr", store.key)
        bucket_name, prefix = self._parse_s3_path(path)
        metadata_key = prefix.rstrip("/") + "/zarr.json"

        logger.debug(
            "Fetching Zarr metadata from bucket '%s' with key '%s'",
            bucket_name,
            metadata_key,
        )
        try:
            zarr_file = self._s3.get_object(Bucket=bucket_name, Key=metadata_key)
        except Exception as exc:
            raise FileNotFoundError(
                f"Could not find Zarr v3 metadata for store {store.pk or store.key}."
            ) from exc

        body = zarr_file["Body"].read().decode("utf-8")
        try:
            metadata = json.loads(body)
        except json.JSONDecodeError as exc:
            # An empty body is the common shape of this: the object exists (so the get above
            # succeeded) but the writer never finished, or the key is a zero-byte placeholder.
            # A bare decoder error names neither the store nor the object it was reading.
            raise ValueError(
                f"The Zarr metadata at s3://{bucket_name}/{metadata_key} is not valid JSON ({exc}). It is {len(body)} bytes and starts: {body[:80]!r}"
            ) from exc

        if metadata.get("zarr_format") == 2:
            raise ValueError(
                "Zarr v2 is not supported. Only Zarr v3 stores are supported."
            )
        if metadata.get("node_type") != "array":
            raise ValueError(
                "Only Zarr v3 ARRAY stores are supported. You may be trying to load metadata for a Zarr group or a non-Zarr object."
            )

        shape = metadata.get("shape")
        chunk_shape = (
            metadata.get("chunk_grid", {}).get("configuration", {}).get("chunk_shape")
        )
        if shape is None or chunk_shape is None:
            raise ValueError(
                "Malformed zarr.json metadata: missing shape or chunk shape."
            )

        parsed = base_models.ZarrMetadata(
            zarr_format=metadata["zarr_format"],
            node_type=metadata["node_type"],
            shape=shape,
            data_type=metadata.get("data_type"),
            chunk_grid=metadata.get("chunk_grid"),
            chunk_key_encoding=metadata.get("chunk_key_encoding"),
            fill_value=metadata.get("fill_value"),
            codecs=metadata.get("codecs") or [],
            attributes=metadata.get("attributes"),
            storage_transformers=metadata.get("storage_transformers"),
            dimension_names=metadata.get("dimension_names"),
        )

        try:
            parsed.validate_sharding()
        except ValueError as exc:
            raise ValueError(
                f"The Zarr metadata at s3://{bucket_name}/{metadata_key} declares an unreadable sharding layout: {exc}"
            ) from exc

        return parsed

    @staticmethod
    def prefix_bucket_keys() -> frozenset[str]:
        """The logical buckets whose stores are prefixes rather than single objects.

        Derived from the store classes -- every ``DatalayerStore`` subclass declares its
        ``bucket_key`` and its ``is_prefix`` -- rather than from a literal here. Before this,
        the grant builder tested ``bucket_key == "zarr"`` while deletion tested ``is_prefix``,
        so the two halves of "this store is a directory" were stated in different places and
        could disagree. A new prefix store type that set only ``is_prefix`` deleted correctly
        and was granted credentials that could neither list nor write its own children -- and
        nothing raised, because an unscoped grant works anyway wherever no role is assumed.

        Imported inside the function: ``arkitekt_datalayer.models`` imports this module.
        """
        from arkitekt_datalayer import models

        return frozenset(
            subclass.bucket_key
            for subclass in models.DatalayerStore.__subclasses__()
            if subclass.is_prefix and subclass.bucket_key
        )

    def _object_resources(
        self, bucket_key: str, object_path: str
    ) -> tuple[str, list[str], bool]:
        """Resolve S3 resources covered by a grant.

        Args:
            bucket_key: Logical datalayer store type.
            object_path: Store-relative object key or prefix.

        Returns:
            A tuple containing the full object key, the covered resource paths,
            and whether bucket listing permission is also required.
        """
        full_key = self.build_object_key(bucket_key, object_path)
        if bucket_key in self.prefix_bucket_keys():
            prefix = full_key.rstrip("/")
            return full_key, [prefix, f"{prefix}/*"], True
        return full_key, [full_key], False

    def _build_policy(
        self, bucket_name: str, bucket_key: str, object_path: str, action: str
    ) -> dict[str, object]:
        """Build an inline session policy for an assumed role.

        Args:
            bucket_name: Physical S3 bucket name.
            bucket_key: Logical datalayer store type.
            object_path: Store-relative object key or prefix.
            action: Requested action such as ``read`` or ``upload``.

        Returns:
            An IAM policy document scoped to the requested object resources.
        """
        _, resources, allow_list = self._object_resources(bucket_key, object_path)
        s3_resources = [
            f"arn:aws:s3:::{bucket_name}/{resource}" for resource in resources
        ]
        # `ListMultipartUploadParts` lets an upload resume: a client that kept its upload id lists
        # the parts that landed under a refreshed grant and sends only the rest. It is an object
        # action on the same resources, so it needs no condition -- unlike listing the bucket's
        # multipart uploads, which would need one MinIO might reject for the whole document.
        action_map = {
            "read": ["s3:GetObject"],
            "upload": [
                "s3:PutObject",
                "s3:AbortMultipartUpload",
                "s3:ListMultipartUploadParts",
            ],
            "delete": ["s3:DeleteObject"],
        }
        # A prefix writer needs more than PutObject: it reads back and rewrites objects inside
        # its own tree as it goes (a zarr rewrites `zarr.json`; a fabriks store writes its
        # manifest after its parts), and a failed multipart leaves garbage only DeleteObject
        # can clear.
        if bucket_key in self.prefix_bucket_keys() and action == "upload":
            action_map["upload"] = [
                "s3:GetObject",
                "s3:PutObject",
                "s3:DeleteObject",
                "s3:AbortMultipartUpload",
                "s3:ListMultipartUploadParts",
            ]

        statements: list[dict[str, object]] = [
            {
                "Effect": "Allow",
                "Action": action_map[action],
                "Resource": s3_resources,
            }
        ]

        if allow_list:
            full_key, _, _ = self._object_resources(bucket_key, object_path)
            prefix = full_key.rstrip("/")
            statements.append(
                {
                    "Effect": "Allow",
                    # `s3:ListBucket` and nothing else. MinIO validates the inline policy when
                    # the role is assumed and rejects the whole document if a condition key is
                    # not valid for every action it covers -- `s3:GetBucketLocation` with an
                    # `s3:prefix` condition fails with "unsupported condition keys
                    # '[s3:prefix]'". That refusal landed in the fallback below, so adding a
                    # harmless-looking action here cost every prefix store its scoping. If a
                    # reader ever turns out to need `GetBucketLocation`, it goes in a separate
                    # statement with no `Condition` -- not back into this one.
                    "Action": ["s3:ListBucket"],
                    "Resource": [f"arn:aws:s3:::{bucket_name}"],
                    "Condition": {
                        "StringLike": {
                            "s3:prefix": [prefix, f"{prefix}/*"],
                        }
                    },
                }
            )

        return {"Version": "2012-10-17", "Statement": statements}

    def _build_general_read_policy(
        self, bucket_name: str, bucket_key: str, organization_id: int
    ) -> dict[str, object]:
        """Build a read-only session policy covering every store of one organization.

        Weaker than :meth:`_build_policy` -- a *general* grant is not asked for one store -- but
        bounded by the organization: every key starts with its organization's segment
        (:meth:`organization_segment`), so the policy names that prefix, inside this logical
        bucket's subpath. Another organization's stores, and another store kind sharing the physical
        bucket under a different subpath, stay out of reach.

        Args:
            bucket_name: Physical S3 bucket name.
            bucket_key: Logical datalayer store type.
            organization_id: The organization whose stores the grant reads.

        Returns:
            An IAM policy document permitting reads under the organization's prefix.
        """
        prefix = self.organization_prefix(bucket_key, organization_id)
        statements: list[dict[str, object]] = [
            {
                "Effect": "Allow",
                "Action": ["s3:GetObject"],
                "Resource": [f"arn:aws:s3:::{bucket_name}/{prefix}/*"],
            }
        ]

        # Same reason as in `_build_policy`: a prefix store is a directory, and a reader that
        # cannot list it cannot discover its chunks. Conditioned on the organization's prefix,
        # so a listing never names another organization's stores.
        if bucket_key in self.prefix_bucket_keys():
            statements.append(
                {
                    "Effect": "Allow",
                    "Action": ["s3:ListBucket"],
                    "Resource": [f"arn:aws:s3:::{bucket_name}"],
                    "Condition": {
                        "StringLike": {"s3:prefix": [f"{prefix}/", f"{prefix}/*"]}
                    },
                }
            )

        return {"Version": "2012-10-17", "Statement": statements}

    def _assume_role(
        self, action: str, duration: int, policy: dict[str, object] | None
    ) -> tuple[str, str, str]:
        """Mint temporary credentials by assuming the configured role.

        The only way this codebase obtains scoped credentials. There is deliberately no
        ``get_session_token`` path any more: MinIO does not route that STS action at all
        (``InvalidParameterValue: Unsupported action GetSessionToken``), so it could only ever
        fail, and it failed *into* the unscoped fallback -- which is why a deployment could run
        for a long time handing out permanent keys with nothing in the logs.

        Args:
            action: Requested action, used to label the STS session.
            duration: Credential lifetime in seconds.
            policy: Inline session policy, or ``None`` for a session bounded only by the
                service account's own policy.

        Returns:
            A tuple of access key, secret key, and session token.

        Raises:
            RuntimeError: If no role is configured, or if STS refuses the request.
        """
        if not self.config.role_arn:
            raise RuntimeError(
                "`DATALAYER.role_arn` is unset, so there is no role to assume and no scoped credentials can be issued. Against an object store without IAM roles (MinIO, RustFS) the value is ignored -- any ARN-shaped string will do -- and the session is scoped by the inline policy alone."
            )

        request: AssumeRoleRequestTypeDef = {
            "RoleArn": self.config.role_arn,
            "RoleSessionName": f"{self.config.session_name}-{action}-{uuid.uuid4().hex[:8]}",
            "DurationSeconds": duration,
        }
        if policy is not None:
            request["Policy"] = json.dumps(policy)
        if self.config.external_id:
            request["ExternalId"] = self.config.external_id

        try:
            credentials = self._sts.assume_role(**request)["Credentials"]
        except Exception as exc:
            raise RuntimeError(
                f"STS refused to issue credentials for a `{action}` session ({exc})."
            ) from exc

        return (
            credentials["AccessKeyId"],
            credentials["SecretAccessKey"],
            credentials["SessionToken"],
        )

    def _unscoped_fallback(self, what: str, cause: Exception) -> tuple[str, str, str]:
        """Hand back this service's own permanent credentials, if that is explicitly allowed.

        This used to be the unconditional behaviour on *any* STS failure, and it is why the
        scoping machinery above was inert: a grant that could not be scoped was indistinguishable
        from one that was, because both returned usable credentials and neither logged. The
        credentials handed out here are the service account's -- cluster-wide ``readwrite``,
        no expiry -- so failing is almost always the better answer.

        Args:
            what: Description of the grant being issued, for the operator reading the log.
            cause: The failure that led here.

        Returns:
            The configured long-lived credentials.

        Raises:
            RuntimeError: Unless ``DATALAYER.allow_unscoped_fallback`` is set.
        """
        if not self.config.allow_unscoped_fallback:
            raise RuntimeError(
                f"Could not issue {what}. Refusing to fall back to this service's own permanent credentials, which are unscoped and never expire; set `DATALAYER.allow_unscoped_fallback` to accept that in development."
            ) from cause

        logger.warning(
            "Issuing %s with this service's own permanent credentials because no session could be minted (%s). The client receives an unscoped, non-expiring key.",
            what,
            cause,
        )
        return (
            self.config.access_key or "",
            self.config.secret_key or "",
            self.config.session_token or "",
        )

    def _issue_temporary_credentials(
        self, bucket_key: str, object_path: str, action: str, expires_in: int
    ) -> tuple[str, str, str]:
        """Issue temporary credentials scoped to one store's objects.

        Args:
            bucket_key: Logical datalayer store type.
            object_path: Store-relative object key or prefix.
            action: Requested action such as ``read`` or ``upload``.
            expires_in: Requested credential lifetime in seconds.

        Returns:
            A tuple of access key, secret key, and session token.

        Raises:
            RuntimeError: If no scoped session could be issued and the unscoped fallback is off.
        """
        conf = self.get_bucket_config(bucket_key)
        duration = self._session_duration(expires_in)
        policy = self._build_policy(conf.bucket, bucket_key, object_path, action)

        try:
            return self._assume_role(action, duration, policy)
        except Exception as exc:  # noqa: BLE001 - every refusal is the fallback's to judge
            return self._unscoped_fallback(
                f"a `{action}` grant on {bucket_key} store {object_path}", exc
            )

    def _issue_temporary_user_access_credentials(
        self, bucket_key: str, organization_id: int, user_id: int, expires_in: int
    ) -> tuple[str, str, str]:
        """Issue temporary read credentials covering every store of one organization in one bucket.

        Args:
            bucket_key: Logical datalayer store type.
            organization_id: The organization ID.
            user_id: The user ID.
            expires_in: Requested credential lifetime in seconds.

        Returns:
            A tuple of access key, secret key, and session token.

        Raises:
            RuntimeError: If no scoped session could be issued and the unscoped fallback is off.
        """
        conf = self.get_bucket_config(bucket_key)
        duration = self._session_duration(expires_in)
        policy = self._build_general_read_policy(
            conf.bucket, bucket_key, organization_id
        )

        try:
            return self._assume_role("read", duration, policy)
        except Exception as exc:  # noqa: BLE001 - every refusal is the fallback's to judge
            return self._unscoped_fallback(
                f"a general read grant on {bucket_key} for organization {organization_id}",
                exc,
            )

    @transaction.atomic
    def generate_media_upload_grant(
        self,
        organization_id: int,
        input: base_models.RequestMediaUploadInput,
        user: "User | None" = None,
    ) -> base_models.MediaUploadGrant:
        """Create a media store and an upload grant scoped to its one key."""
        from arkitekt_datalayer import models

        self.get_bucket_config(
            "media"
        )  # refuses an unconfigured bucket before a store is made

        budget = self._admit_upload("media", organization_id, user, input.file_size)
        key = self._new_key(organization_id)
        store = models.MediaStore.objects.create(
            organization_id=organization_id,
            creator=user,
            upload_expires_at=self._upload_deadline(),
            declared_bytes=input.file_size,
            path=self.build_store_path("media", key),
            key=key,
            bucket="media",
            original_file_name=input.original_file_name,
            content_type=input.content_type,
            max_bytes=budget,
        )
        return self._build_media_upload_grant(store)

    def _build_media_upload_grant(
        self, store: "models.MediaStore", ttl: int | None = None
    ) -> base_models.MediaUploadGrant:
        """Issue an upload grant for a media store that already exists: on request, and again on refresh."""
        conf = self.get_bucket_config("media")
        ttl = ttl or self._session_duration()
        access_key, secret_key, session_token = self._issue_temporary_credentials(
            "media", store.key, "upload", ttl
        )
        full_key = self.build_object_key("media", store.key)

        return base_models.MediaUploadGrant(
            access_key=access_key,
            secret_key=secret_key,
            session_token=session_token,
            bucket=conf.bucket,
            region=self.config.region,
            key=full_key,
            path=self.build_store_path("media", store.key),
            expires_in=ttl,
            max_bytes=store.max_bytes
            if store.max_bytes is not None
            else conf.default_max_bytes,
            original_file_name=store.original_file_name,
            upload_file_name=store.get_upload_file_name(),
            upload_content_type=store.content_type,
            store=str(store.pk),
        )

    @transaction.atomic
    def generate_kulisse_upload_grant(
        self,
        organization_id: int,
        input: base_models.RequestKulisseUploadInput,
        user: "User | None" = None,
    ) -> base_models.KulisseUploadGrant:
        """Create a kulisse store and an upload grant scoped to its one key.

        Nothing about the model is taken from the caller beyond its file name and size: the file
        states the rest, and :meth:`finish_kulisse_upload` reads it.
        """
        from arkitekt_datalayer import models

        self.get_bucket_config(
            "kulisse"
        )  # refuses an unconfigured bucket before a store is made
        declared = input.file_size
        policy = self.config.kulisse_policy.policy()
        if declared is not None and declared > policy.max_size:
            raise kulisse_format.KulisseRefused(
                "too_large",
                f"the model is {declared} bytes, over the limit of {policy.max_size}",
            )

        budget = min(
            self._admit_upload("kulisse", organization_id, user, declared),
            policy.max_size,
        )
        key = self._new_key(organization_id)
        store = models.KulisseStore.objects.create(
            organization_id=organization_id,
            creator=user,
            upload_expires_at=self._upload_deadline(),
            declared_bytes=declared,
            path=self.build_store_path("kulisse", key),
            key=key,
            bucket="kulisse",
            original_file_name=input.original_file_name,
            content_type="model/gltf-binary",
            max_bytes=budget,
        )
        return self._build_kulisse_upload_grant(store)

    def _build_kulisse_upload_grant(
        self, store: "models.KulisseStore", ttl: int | None = None
    ) -> base_models.KulisseUploadGrant:
        """Issue an upload grant for a kulisse store that already exists: on request, and again on refresh."""
        conf = self.get_bucket_config("kulisse")
        ttl = ttl or self._session_duration()
        access_key, secret_key, session_token = self._issue_temporary_credentials(
            "kulisse", store.key, "upload", ttl
        )

        return base_models.KulisseUploadGrant(
            access_key=access_key,
            secret_key=secret_key,
            session_token=session_token,
            bucket=conf.bucket,
            region=self.config.region,
            key=self.build_object_key("kulisse", store.key),
            path=self.build_store_path("kulisse", store.key),
            expires_in=ttl,
            max_bytes=store.max_bytes
            if store.max_bytes is not None
            else conf.default_max_bytes,
            original_file_name=store.original_file_name,
            upload_file_name=store.get_upload_file_name(),
            upload_content_type=store.content_type,
            store=str(store.pk),
        )

    def finish_kulisse_upload(
        self,
        organization_id: int,
        input: base_models.FinishKulisseUploadInput,
        user: "User | None" = None,
    ) -> "models.KulisseStore":
        """Mark a kulisse upload complete, which is when the model is read and checked.

        Not bookkeeping: ``fill_info`` reads the header and the JSON chunk and refuses a file
        that is not a model this server registers, so a broken upload fails here rather than in
        a viewer.
        """
        from arkitekt_datalayer import models

        return self._finish_store_upload(
            models.KulisseStore, organization_id, input.store_id, input.valid, user
        )

    def read_kulisse_model(
        self, store: "models.KulisseStore", size: int
    ) -> kulisse_format.KulisseManifest:
        """Read and check the model in ``store``, whose object is ``size`` bytes, by range."""
        return kulisse_format.read_model(
            lambda start, length: self.read_object_range(
                store.bucket, store.key, start, length
            ),
            size,
            self.config.kulisse_policy.policy(),
            where=f"kulisse store {store.pk}" if store.pk else "the model",
        )

    def generate_kulisse_access_grant(
        self, store: "models.KulisseStore", *, expires_in: int | None = None
    ) -> base_models.KulisseAccessGrant:
        """Read credentials for one kulisse model."""
        conf = self.get_bucket_config("kulisse")
        ttl = self._session_duration(expires_in)
        access_key, secret_key, session_token = self._issue_temporary_credentials(
            "kulisse", store.key, "read", ttl
        )
        return base_models.KulisseAccessGrant(
            access_key=access_key,
            secret_key=secret_key,
            session_token=session_token,
            region=self.config.region,
            bucket=conf.bucket,
            key=self.build_object_key("kulisse", store.key),
            path=self.build_store_path("kulisse", store.key),
            expires_in=ttl,
            store=str(store.pk) if store.pk is not None else None,
        )

    def generate_general_kulisse_access_grant(
        self, organization_id: int, user_id: int, expires_in: int | None = None
    ) -> base_models.GeneralKulisseAccessGrant:
        """Read credentials for the kulisse bucket."""
        conf = self.get_bucket_config("kulisse")
        ttl = self._session_duration(expires_in)
        access_key, secret_key, session_token = (
            self._issue_temporary_user_access_credentials(
                "kulisse", organization_id, user_id, ttl
            )
        )
        return base_models.GeneralKulisseAccessGrant(
            access_key=access_key,
            secret_key=secret_key,
            session_token=session_token,
            region=self.config.region,
            bucket=conf.bucket,
            prefix=self.organization_prefix("kulisse", organization_id),
            expires_in=ttl,
        )

    @transaction.atomic
    def generate_bigfile_upload_grant(
        self,
        organization_id: int,
        input: base_models.RequestBigFileUploadInput,
        user: "User | None" = None,
    ) -> base_models.BigFileUploadGrant:
        """Create a big file store and upload grant."""
        from arkitekt_datalayer import models

        self.get_bucket_config(
            "bigfile"
        )  # refuses an unconfigured bucket before a store is made

        budget = self._admit_upload("bigfile", organization_id, user, input.file_size)
        key = self._new_key(organization_id)
        store = models.BigFileStore.objects.create(
            organization_id=organization_id,
            creator=user,
            upload_expires_at=self._upload_deadline(),
            declared_bytes=input.file_size,
            path=self.build_store_path("bigfile", key),
            key=key,
            bucket="bigfile",
            original_file_name=input.original_file_name,
            content_type=input.content_type,
            max_bytes=budget,
        )
        return self._build_bigfile_upload_grant(store)

    def _build_bigfile_upload_grant(
        self, store: "models.BigFileStore", ttl: int | None = None
    ) -> base_models.BigFileUploadGrant:
        """Issue an upload grant for a bigfile store that already exists: on request, and again on refresh."""
        conf = self.get_bucket_config("bigfile")
        ttl = ttl or self._session_duration()
        access_key, secret_key, session_token = self._issue_temporary_credentials(
            "bigfile", store.key, "upload", ttl
        )
        full_key = self.build_object_key("bigfile", store.key)

        return base_models.BigFileUploadGrant(
            access_key=access_key,
            secret_key=secret_key,
            session_token=session_token,
            bucket=conf.bucket,
            region=self.config.region,
            key=full_key,
            path=self.build_store_path("bigfile", store.key),
            expires_in=ttl,
            max_bytes=store.max_bytes
            if store.max_bytes is not None
            else conf.default_max_bytes,
            original_file_name=store.original_file_name,
            upload_file_name=store.get_upload_file_name(),
            upload_content_type=store.content_type,
            store=str(store.pk),
            # From the declared size: the client's parts must be cut where the digest's are,
            # and the declared size is the one both sides know before a byte is sent.
            part_size=part_size_for(store.declared_bytes or 0),
        )

    def _build_sparse_upload_grant(
        self, store: "models.SparseStore", ttl: int | None = None
    ) -> base_models.SparseUploadGrant:
        """Issue an upload grant for a sparse store that already exists.

        Split out so credentials can be reissued for the same store without minting a second
        one, exactly as :meth:`_build_zarr_upload_grant` is. Everything is derived from the
        store row, so a reissued grant addresses the same prefix -- only the credentials and
        their expiry are new.
        """
        conf = self.get_bucket_config("zarr")
        ttl = ttl or self._session_duration()
        access_key, secret_key, session_token = self._issue_temporary_credentials(
            "zarr", store.key, "upload", ttl
        )

        return base_models.SparseUploadGrant(
            access_key=access_key,
            secret_key=secret_key,
            session_token=session_token,
            bucket=conf.bucket,
            region=self.config.region,
            key=self.build_object_key("zarr", store.key),
            path=self.build_store_path("zarr", store.key),
            expires_in=ttl,
            max_bytes=store.max_bytes
            if store.max_bytes is not None
            else conf.default_max_bytes,
            upload_file_name=store.get_upload_file_name(),
            store=str(store.pk),
        )

    @transaction.atomic
    def generate_sparse_upload_grant(
        self, organization_id: int, user: "User | None" = None
    ) -> base_models.SparseUploadGrant:
        """Create a sparse store and a prefix upload grant.

        The grant covers the whole prefix and permits read-back and delete inside it, because a
        sparse store is written as a tree: three arrays, each in chunks. Nothing about the
        matrix is taken from the caller -- the group states it, and ``fill_info`` reads it when
        the upload is finished.

        In the zarr bucket, because a sparse matrix *is* a zarr tree. See
        :class:`~arkitekt_datalayer.models.SparseStore`.
        """
        from arkitekt_datalayer import models

        self.get_bucket_config("zarr")

        budget = self._admit_upload("zarr", organization_id, user, None)
        key = self._new_key(organization_id)
        store = models.SparseStore.objects.create(
            organization_id=organization_id,
            creator=user,
            upload_expires_at=self._upload_deadline(),
            path=self.build_store_path("zarr", key),
            key=key,
            bucket="zarr",
            max_bytes=budget,
        )
        return self._build_sparse_upload_grant(store)

    def finish_sparse_upload(
        self,
        organization_id: int,
        input: base_models.FinishSparseUploadInput,
        user: "User | None" = None,
    ) -> "models.SparseStore":
        """Mark a sparse upload complete, which is when its group metadata is read.

        Not bookkeeping: ``fill_info`` fetches the group's attributes and each array's, and
        refuses the store if the encoding is absent, an array is missing, or ``indptr``
        contradicts the declared shape -- so an interrupted upload fails here rather than
        surviving as a store a reader discovers is broken.
        """
        from arkitekt_datalayer import models

        return self._finish_store_upload(
            models.SparseStore, organization_id, input.store_id, input.valid, user
        )

    def generate_sparse_access_grant(
        self, store: "models.SparseStore"
    ) -> base_models.SparseAccessGrant:
        """Return read credentials covering a sparse store's whole prefix."""
        conf = self.get_bucket_config("zarr")
        ttl = self._session_duration()
        access_key, secret_key, session_token = self._issue_temporary_credentials(
            "zarr", store.key, "read", ttl
        )

        return base_models.SparseAccessGrant(
            access_key=access_key,
            secret_key=secret_key,
            session_token=session_token,
            bucket=conf.bucket,
            region=self.config.region,
            key=self.build_object_key("zarr", store.key),
            path=store.path or self.build_store_path("zarr", store.key),
            expires_in=ttl,
            store=str(store.pk),
        )

    def generate_general_sparse_access_grant(
        self, organization_id: int, user_id: int, expires_in: int | None = None
    ) -> base_models.GeneralSparseAccessGrant:
        """Return organization-wide read credentials for sparse stores."""
        conf = self.get_bucket_config("zarr")
        ttl = self._session_duration(expires_in)
        access_key, secret_key, session_token = (
            self._issue_temporary_user_access_credentials(
                "zarr", organization_id, user_id, ttl
            )
        )

        return base_models.GeneralSparseAccessGrant(
            access_key=access_key,
            secret_key=secret_key,
            session_token=session_token,
            bucket=conf.bucket,
            prefix=self.organization_prefix("zarr", organization_id),
            region=self.config.region,
            expires_in=ttl,
        )

    @transaction.atomic
    def generate_fabriks_upload_grant(
        self, organization_id: int, user: "User | None" = None
    ) -> base_models.FabriksUploadGrant:
        """Create a fabriks store and a prefix upload grant.

        The grant covers the whole prefix and permits read-back and delete inside it, because
        a fabriks store is written as a tree: parts first, manifest last. Nothing about the
        meshes is taken from the caller -- the manifest states it, and ``fill_info`` reads it
        when the upload is finished.
        """
        from arkitekt_datalayer import models

        self.get_bucket_config(
            "fabriks"
        )  # refuses an unconfigured bucket before a store is made

        budget = self._admit_upload("fabriks", organization_id, user, None)
        key = self._new_key(organization_id)
        store = models.FabriksStore.objects.create(
            organization_id=organization_id,
            creator=user,
            upload_expires_at=self._upload_deadline(),
            path=self.build_store_path("fabriks", key),
            key=key,
            bucket="fabriks",
            max_bytes=budget,
        )
        return self._build_fabriks_upload_grant(store)

    def _build_fabriks_upload_grant(
        self, store: "models.FabriksStore", ttl: int | None = None
    ) -> base_models.FabriksUploadGrant:
        """Issue an upload grant for a fabriks store that already exists: on request, and again on refresh."""
        conf = self.get_bucket_config("fabriks")
        ttl = ttl or self._session_duration()
        access_key, secret_key, session_token = self._issue_temporary_credentials(
            "fabriks", store.key, "upload", ttl
        )
        full_key = self.build_object_key("fabriks", store.key)

        return base_models.FabriksUploadGrant(
            access_key=access_key,
            secret_key=secret_key,
            session_token=session_token,
            bucket=conf.bucket,
            region=self.config.region,
            key=full_key,
            path=self.build_store_path("fabriks", store.key),
            expires_in=ttl,
            max_bytes=store.max_bytes
            if store.max_bytes is not None
            else conf.default_max_bytes,
            upload_file_name=store.get_upload_file_name(),
            store=str(store.pk),
        )

    def finish_fabriks_upload(
        self,
        organization_id: int,
        input: base_models.FinishFabriksUploadInput,
        user: "User | None" = None,
    ) -> "models.FabriksStore":
        """Mark a fabriks upload complete, which is when its manifest is read.

        Unlike an object store, this is not bookkeeping: ``fill_info`` fetches ``fabriks.json``
        and refuses the store if it is absent or unreadable, so an interrupted upload fails
        here rather than surviving as a store that a renderer discovers is broken.
        """
        from arkitekt_datalayer import models

        return self._finish_store_upload(
            models.FabriksStore, organization_id, input.store_id, input.valid, user
        )

    def generate_fabriks_access_grant(
        self, store: "models.FabriksStore"
    ) -> base_models.FabriksAccessGrant:
        """Return read credentials covering a fabriks store's whole prefix."""
        conf = self.get_bucket_config("fabriks")
        ttl = self._session_duration()
        access_key, secret_key, session_token = self._issue_temporary_credentials(
            "fabriks", store.key, "read", ttl
        )

        return base_models.FabriksAccessGrant(
            access_key=access_key,
            secret_key=secret_key,
            session_token=session_token,
            bucket=conf.bucket,
            region=self.config.region,
            key=self.build_object_key("fabriks", store.key),
            path=store.path or self.build_store_path("fabriks", store.key),
            expires_in=ttl,
            store=str(store.pk),
        )

    def generate_general_fabriks_access_grant(
        self, organization_id: int, user_id: int, expires_in: int | None = None
    ) -> base_models.GeneralFabriksAccessGrant:
        """Return organization-wide read credentials for fabriks stores."""
        conf = self.get_bucket_config("fabriks")
        ttl = self._session_duration(expires_in)
        access_key, secret_key, session_token = (
            self._issue_temporary_user_access_credentials(
                "fabriks", organization_id, user_id, ttl
            )
        )

        return base_models.GeneralFabriksAccessGrant(
            access_key=access_key,
            secret_key=secret_key,
            session_token=session_token,
            bucket=conf.bucket,
            prefix=self.organization_prefix("fabriks", organization_id),
            region=self.config.region,
            expires_in=ttl,
        )

    def get_konnektion_metadata(
        self, store: "models.KonnektionStore"
    ) -> base_models.KonnektionMetadata:
        """Read a konnektion store's manifest.

        One GET of one small object, at registration only -- the same shape as
        :meth:`get_fabriks_metadata` and for the same reason: the artifact describes itself, so
        the server reads rather than asks.

        The parsing lives in :mod:`arkitekt_datalayer.konnektion`, which reads the wire format with `json`
        and no dependency on the `konnektion` package that writes it.

        Args:
            store: Konnektion store whose prefix should be inspected.

        Returns:
            The parsed manifest.

        Raises:
            FileNotFoundError: If ``konnektion.json`` is missing.
            ValueError: If the manifest is malformed or its version unsupported.
        """
        path = store.path or self.build_store_path("konnektion", store.key)
        bucket_name, prefix = self._parse_s3_path(path)
        manifest_key = prefix.rstrip("/") + "/" + konnektion_format.MANIFEST_NAME
        location = f"s3://{bucket_name}/{manifest_key}"

        logger.debug(
            "Fetching konnektion manifest from bucket '%s' with key '%s'",
            bucket_name,
            manifest_key,
        )
        try:
            manifest_file = self._s3.get_object(Bucket=bucket_name, Key=manifest_key)
        except Exception as exc:
            # A missing manifest is the ordinary shape of an interrupted upload, because the
            # writer lands it last. Naming that is more useful than "not found".
            raise FileNotFoundError(
                f"No `{konnektion_format.MANIFEST_NAME}` at {location}, so this prefix is not a readable konnektion store. A writer uploads the manifest last, so an interrupted run leaves exactly this."
            ) from exc

        manifest = konnektion_format.parse_manifest(
            manifest_file["Body"].read(), where=f"The konnektion manifest at {location}"
        )

        return base_models.KonnektionMetadata(
            spec_version=manifest.spec_version,
            grid=manifest.grid,
            encoding=manifest.encoding,
            axes=manifest.axes,
            attributes=manifest.attributes,
            counts=manifest.counts,
            files=manifest.files,
        )

    @transaction.atomic
    def generate_konnektion_upload_grant(
        self, organization_id: int, user: "User | None" = None
    ) -> base_models.KonnektionUploadGrant:
        """Create a konnektion store and a prefix upload grant.

        The grant covers the whole prefix and permits read-back and delete inside it, because a
        konnektion store is written as a tree: parts first, manifest last. Nothing about the
        networks is taken from the caller -- the manifest states it, and ``fill_info`` reads it
        when the upload is finished.
        """
        from arkitekt_datalayer import models

        self.get_bucket_config(
            "konnektion"
        )  # refuses an unconfigured bucket before a store is made

        budget = self._admit_upload("konnektion", organization_id, user, None)
        key = self._new_key(organization_id)
        store = models.KonnektionStore.objects.create(
            organization_id=organization_id,
            creator=user,
            upload_expires_at=self._upload_deadline(),
            path=self.build_store_path("konnektion", key),
            key=key,
            bucket="konnektion",
            max_bytes=budget,
        )
        return self._build_konnektion_upload_grant(store)

    def _build_konnektion_upload_grant(
        self, store: "models.KonnektionStore", ttl: int | None = None
    ) -> base_models.KonnektionUploadGrant:
        """Issue an upload grant for a konnektion store that already exists: on request, and again on refresh."""
        conf = self.get_bucket_config("konnektion")
        ttl = ttl or self._session_duration()
        access_key, secret_key, session_token = self._issue_temporary_credentials(
            "konnektion", store.key, "upload", ttl
        )
        full_key = self.build_object_key("konnektion", store.key)

        return base_models.KonnektionUploadGrant(
            access_key=access_key,
            secret_key=secret_key,
            session_token=session_token,
            bucket=conf.bucket,
            region=self.config.region,
            key=full_key,
            path=self.build_store_path("konnektion", store.key),
            expires_in=ttl,
            max_bytes=store.max_bytes
            if store.max_bytes is not None
            else conf.default_max_bytes,
            upload_file_name=store.get_upload_file_name(),
            store=str(store.pk),
        )

    def finish_konnektion_upload(
        self,
        organization_id: int,
        input: base_models.FinishKonnektionUploadInput,
        user: "User | None" = None,
    ) -> "models.KonnektionStore":
        """Mark a konnektion upload complete, which is when its manifest is read.

        Unlike an object store, this is not bookkeeping: ``fill_info`` fetches
        ``konnektion.json`` and refuses the store if it is absent or unreadable, so an
        interrupted upload fails here rather than surviving as a store that a renderer
        discovers is broken.
        """
        from arkitekt_datalayer import models

        return self._finish_store_upload(
            models.KonnektionStore, organization_id, input.store_id, input.valid, user
        )

    def generate_konnektion_access_grant(
        self, store: "models.KonnektionStore"
    ) -> base_models.KonnektionAccessGrant:
        """Return read credentials covering a konnektion store's whole prefix."""
        conf = self.get_bucket_config("konnektion")
        ttl = self._session_duration()
        access_key, secret_key, session_token = self._issue_temporary_credentials(
            "konnektion", store.key, "read", ttl
        )

        return base_models.KonnektionAccessGrant(
            access_key=access_key,
            secret_key=secret_key,
            session_token=session_token,
            bucket=conf.bucket,
            region=self.config.region,
            key=self.build_object_key("konnektion", store.key),
            path=store.path or self.build_store_path("konnektion", store.key),
            expires_in=ttl,
            store=str(store.pk),
        )

    def generate_general_konnektion_access_grant(
        self, organization_id: int, user_id: int, expires_in: int | None = None
    ) -> base_models.GeneralKonnektionAccessGrant:
        """Return organization-wide read credentials for konnektion stores."""
        conf = self.get_bucket_config("konnektion")
        ttl = self._session_duration(expires_in)
        access_key, secret_key, session_token = (
            self._issue_temporary_user_access_credentials(
                "konnektion", organization_id, user_id, ttl
            )
        )

        return base_models.GeneralKonnektionAccessGrant(
            access_key=access_key,
            secret_key=secret_key,
            session_token=session_token,
            bucket=conf.bucket,
            prefix=self.organization_prefix("konnektion", organization_id),
            region=self.config.region,
            expires_in=ttl,
        )

    def _build_zarr_upload_grant(
        self, store: "models.ZarrStore", ttl: int | None = None
    ) -> base_models.ZarrUploadGrant:
        """Issue an upload grant for a Zarr store that already exists.

        Split out from :meth:`generate_zarr_upload_grant` so credentials can be issued a second
        time for the same store without minting a second one. Everything here is derived from
        the store row, so a reissued grant addresses the same prefix as the first -- only the
        credentials and their expiry are new.
        """
        conf = self.get_bucket_config("zarr")
        ttl = ttl or self._session_duration()
        access_key, secret_key, session_token = self._issue_temporary_credentials(
            "zarr", store.key, "upload", ttl
        )

        return base_models.ZarrUploadGrant(
            access_key=access_key,
            secret_key=secret_key,
            session_token=session_token,
            bucket=conf.bucket,
            region=self.config.region,
            key=self.build_object_key("zarr", store.key),
            path=self.build_store_path("zarr", store.key),
            expires_in=ttl,
            max_bytes=store.max_bytes
            if store.max_bytes is not None
            else conf.default_max_bytes,
            original_file_name=store.original_file_name,
            upload_file_name=store.get_upload_file_name(),
            upload_content_type=store.content_type,
            store=str(store.pk),
        )

    @transaction.atomic
    def generate_zarr_upload_grant(
        self,
        organization_id: int,
        input: base_models.RequestZarrUploadInput,
        user: "User | None" = None,
    ) -> base_models.ZarrUploadGrant:
        """Create a Zarr store and upload grant."""
        from arkitekt_datalayer import models

        self.get_bucket_config("zarr")

        budget = self._admit_upload("zarr", organization_id, user, None)
        key = self._new_key(organization_id)
        store = models.ZarrStore.objects.create(
            organization_id=organization_id,
            creator=user,
            upload_expires_at=self._upload_deadline(),
            path=self.build_store_path("zarr", key),
            key=key,
            bucket="zarr",
            shape=input.shape,
            chunks=input.chunks,
            version=input.version,
            # Recorded so `finish` can compare what was advertised against what was delivered.
            # Nothing rejects an overrun -- see `DatalayerStore.max_bytes`.
            max_bytes=budget,
        )

        return self._build_zarr_upload_grant(store)

    @transaction.atomic
    def generate_parquet_upload_grant(
        self,
        organization_id: int,
        input: base_models.RequestParquetUploadInput,
        user: "User | None" = None,
    ) -> base_models.ParquetUploadGrant:
        """Create a parquet store and upload grant."""
        from arkitekt_datalayer import models

        self.get_bucket_config(
            "parquet"
        )  # refuses an unconfigured bucket before a store is made

        budget = self._admit_upload("parquet", organization_id, user, None)
        key = self._new_key(organization_id)
        store = models.ParquetStore.objects.create(
            organization_id=organization_id,
            creator=user,
            upload_expires_at=self._upload_deadline(),
            path=self.build_store_path("parquet", key),
            key=key,
            bucket="parquet",
            max_bytes=budget,
        )
        return self._build_parquet_upload_grant(store)

    def _build_parquet_upload_grant(
        self, store: "models.ParquetStore", ttl: int | None = None
    ) -> base_models.ParquetUploadGrant:
        """Issue an upload grant for a parquet store that already exists: on request, and again on refresh."""
        conf = self.get_bucket_config("parquet")
        ttl = ttl or self._session_duration()
        access_key, secret_key, session_token = self._issue_temporary_credentials(
            "parquet", store.key, "upload", ttl
        )
        full_key = self.build_object_key("parquet", store.key)

        return base_models.ParquetUploadGrant(
            access_key=access_key,
            secret_key=secret_key,
            session_token=session_token,
            bucket=conf.bucket,
            region=self.config.region,
            key=full_key,
            path=self.build_store_path("parquet", store.key),
            expires_in=ttl,
            max_bytes=store.max_bytes
            if store.max_bytes is not None
            else conf.default_max_bytes,
            original_file_name=store.original_file_name,
            upload_file_name=store.get_upload_file_name(),
            upload_content_type=store.content_type,
            store=str(store.pk),
        )

    def _upload_grant_builders(
        self,
    ) -> dict[type["models.DatalayerStore"], Callable[..., base_models.BaseModel]]:
        """The grant builder of every store kind, which is what makes every kind refreshable."""
        from arkitekt_datalayer import models

        return {
            models.MediaStore: self._build_media_upload_grant,
            models.KulisseStore: self._build_kulisse_upload_grant,
            models.BigFileStore: self._build_bigfile_upload_grant,
            models.SparseStore: self._build_sparse_upload_grant,
            models.FabriksStore: self._build_fabriks_upload_grant,
            models.KonnektionStore: self._build_konnektion_upload_grant,
            models.ZarrStore: self._build_zarr_upload_grant,
            models.ParquetStore: self._build_parquet_upload_grant,
        }

    def refresh_upload_grant(
        self,
        model_class: type[StoreModel],
        organization_id: int,
        store_id: str,
        user: "User | None" = None,
    ) -> base_models.BaseModel:
        """Reissue upload credentials for an upload that is still in flight, to the same key.

        A grant's credentials expire (``session_duration_seconds``, an hour by default), and a
        write that outlives them dies partway through -- the larger the store, the likelier.
        A refresh lets the uploader carry on against the *same* key: a multipart upload lists
        its parts and continues, a prefix writer keeps writing its tree. Minting a new store
        instead would leave the first one's bytes behind.

        Bounded three ways: only the uploader may refresh (:meth:`_uploaders_store`), never a
        finished store (whose bytes may be referenced, so write credentials would be an
        overwrite), and never past ``max_upload_seconds`` after the upload started -- each
        refresh pushes the store's deadline forward, so without a cap an unfinished store
        would never be abandoned.

        Raises:
            model_class.DoesNotExist: If no such store belongs to this organization.
            PermissionError: If the caller did not request this upload.
            ValueError: If the upload is finished, abandoned, or has run out its time.
        """
        store = self._uploaders_store(model_class, organization_id, store_id, user)
        if store.populated:
            raise ValueError(
                f"{model_class.__name__} {store_id} is already finished, so there is nothing to resume: its bytes may be referenced and write credentials for them would be an overwrite. Upload a new store instead."
            )

        remaining = (
            store.created_at
            + datetime.timedelta(seconds=self.config.max_upload_seconds)
            - timezone.now()
        ).total_seconds()
        if remaining <= 0:
            raise ValueError(
                f"{model_class.__name__} {store_id} has run for its whole {self.config.max_upload_seconds} seconds: finish it with the credentials it holds, or upload a new store."
            )
        ttl = self._session_duration(
            int(min(self.config.session_duration_seconds, remaining))
        )
        store.upload_expires_at = self._upload_deadline(store.created_at, ttl)
        store.save(update_fields=["upload_expires_at"])
        return self._upload_grant_builders()[model_class](store, ttl)

    def _uploaders_store(
        self,
        model_class: type[StoreModel],
        organization_id: int,
        store_id: str,
        user: "User | None",
    ) -> StoreModel:
        """The store an upload step acts on, if the caller is the one who requested it.

        Scoped to the organization like every store lookup, and then to the uploader: finish and
        refresh are steps *of one upload*, and letting another member of the organization take
        them would let them finish a colleague's upload with their own bytes or reopen it for
        writing. A store with no creator was made by the server itself, and only a call with no
        user (the server again) may act on it.

        Raises:
            model_class.DoesNotExist: If no such store belongs to this organization.
            PermissionError: If the caller is not the store's uploader.
            ValueError: If the upload is unfinished and past its deadline (abandoned).
        """
        store = model_class.objects.get(id=store_id, organization_id=organization_id)
        caller_id = user.pk if user is not None else None
        if store.creator_id != caller_id:  # pyright: ignore[reportAttributeAccessIssue] - Django adds `<fk>_id` to the model
            raise PermissionError(
                f"{model_class.__name__} {store_id} is another user's upload: only the user who requested it may finish or continue it."
            )
        if (
            not store.populated
            and store.upload_expires_at is not None
            and store.upload_expires_at < timezone.now()
        ):
            raise ValueError(
                f"{model_class.__name__} {store_id} is an abandoned upload: its credentials expired without a refresh and it was not finished in time. Request a new upload."
            )
        return cast(StoreModel, store)

    def _finish_store_upload(
        self,
        model_class: type[StoreModel],
        organization_id: int,
        store_id: str,
        valid: bool,
        user: "User | None",
    ) -> StoreModel:
        """Finalize a created store after upload completion.

        One way only: a populated store is never unpopulated again. Its bytes may already be
        referenced, and an unpopulated store is refreshable -- so a ``valid=False`` that could
        reach a finished store would hand out write credentials for live data. A second
        ``valid=True`` returns the store as it is rather than reading it again: what was checked
        stays what is recorded.

        Args:
            model_class: Store model type to load.
            store_id: Primary key of the store row.
            valid: Whether the upload succeeded and should be marked populated. ``False`` ends an
                unfinished upload: it can no longer be refreshed or finished, and is purged.
            user: The caller, who must be the user who requested the upload.

        Returns:
            The updated store instance.

        Raises:
            PermissionError: If the caller did not request this upload.
            ValueError: If ``valid=False`` names a store that is already finished.
        """
        store = self._uploaders_store(model_class, organization_id, store_id, user)
        if store.populated:
            if not valid:
                raise ValueError(
                    f"{model_class.__name__} {store_id} is already finished: its upload cannot be marked failed after the fact."
                )
            return store
        if valid:
            store.fill_info(self)
            self._warn_on_overrun(store)
        else:
            # A failed upload ends now: its reservation is released and the next sweep deletes it.
            store.upload_expires_at = timezone.now()
            store.save(update_fields=["upload_expires_at"])
        return store

    def _warn_on_overrun(self, store: "models.DatalayerStore") -> None:
        """Log an upload that delivered more than the ``max_bytes`` its grant advertised.

        The only point at which the budget can be checked at all: S3 enforces no size limit on
        a credential grant, so an upload that exceeds its budget succeeds and finishes valid.
        Recording both numbers makes that visible instead of merely true.

        **Measurement, not enforcement.** An overrun is logged and the store stays populated,
        because refusing here would reject uploads that were never told a real budget -- every
        zarr grant advertises the configured default, which clients do not size. Deciding what
        a cap should mean is a separate change to the grant request.

        The measuring itself happens in ``fill_info``, not here: the core create mutations
        finalize a store without ever reaching this method, and a size recorded only on the
        finish path was null for most stores. This reads what ``fill_info`` wrote, and says
        nothing when it could not write anything.
        """
        delivered = store.size_bytes
        if delivered is None or store.max_bytes is None or delivered <= store.max_bytes:
            return

        logger.warning(
            "%s store %s delivered %d bytes against an advertised budget of %d (%.1fx). Nothing rejected it: a session policy bounds what a credential may write, not how much.",
            store.bucket,
            store.pk,
            delivered,
            store.max_bytes,
            delivered / store.max_bytes,
        )

    def finish_media_upload(
        self,
        organization_id: int,
        input: base_models.FinishMediaUploadInput,
        user: "User | None" = None,
    ) -> "models.MediaStore":
        """Mark a media upload as complete.

        Args:
            input: Completion payload for the media store.

        Returns:
            The finalized media store.
        """
        from arkitekt_datalayer import models

        return self._finish_store_upload(
            models.MediaStore, organization_id, input.store_id, input.valid, user
        )

    def finish_bigfile_upload(
        self,
        organization_id: int,
        input: base_models.FinishBigFileUploadInput,
        user: "User | None" = None,
    ) -> "models.BigFileStore":
        """Mark a big file upload as complete.

        Args:
            input: Completion payload for the big file store.

        Returns:
            The finalized big file store.
        """
        from arkitekt_datalayer import models

        return self._finish_store_upload(
            models.BigFileStore, organization_id, input.store_id, input.valid, user
        )

    def finish_zarr_upload(
        self,
        organization_id: int,
        input: base_models.FinishZarrUploadInput,
        user: "User | None" = None,
    ) -> "models.ZarrStore":
        """Mark a Zarr upload as complete.

        Args:
            input: Completion payload for the Zarr store.

        Returns:
            The finalized Zarr store.
        """
        from arkitekt_datalayer import models

        return self._finish_store_upload(
            models.ZarrStore, organization_id, input.store_id, input.valid, user
        )

    def finish_parquet_upload(
        self,
        organization_id: int,
        input: base_models.FinishParquetUploadInput,
        user: "User | None" = None,
    ) -> "models.ParquetStore":
        """Mark a parquet upload as complete.

        Args:
            input: Completion payload for the parquet store.

        Returns:
            The finalized parquet store.
        """
        from arkitekt_datalayer import models

        return self._finish_store_upload(
            models.ParquetStore, organization_id, input.store_id, input.valid, user
        )

    def get_object_size(self, bucket_key: str, object_key: str) -> int:
        """Get the size of an object in bytes.

        Args:
            bucket_key: Logical datalayer store type.
            object_key: The full S3 key, as :meth:`build_object_key` returns it.

        Returns:
            The size of the object in bytes.

        Raises:
            FileNotFoundError: If there is no object at the key.
        """
        bucket_config = self.get_bucket_config(bucket_key)
        try:
            response = self._s3.head_object(Bucket=bucket_config.bucket, Key=object_key)
            return response["ContentLength"]
        except Exception as exc:
            raise FileNotFoundError(
                f"Could not retrieve object size for s3://{bucket_config.bucket}/{object_key}."
            ) from exc

    def generate_file_read_url(
        self,
        bucket_key: str,
        object_path: str,
        *,
        store_id: str | None = None,
        expires_in: int | None = None,
    ) -> AccessGrant:
        """Build a generic read access grant.

        Args:
            bucket_key: Logical datalayer store type.
            object_path: Store-relative object key or prefix.
            store_id: Optional backing store identifier.
            expires_in: Optional credential lifetime override in seconds.

        Returns:
            Temporary credentials scoped to reading the requested object.
        """
        conf = self.get_bucket_config(bucket_key)
        ttl = self._session_duration(expires_in)
        access_key, secret_key, session_token = self._issue_temporary_credentials(
            bucket_key, object_path, "read", ttl
        )
        full_key = self.build_object_key(bucket_key, object_path)
        return base_models.AccessGrant(
            access_key=access_key,
            secret_key=secret_key,
            session_token=session_token,
            bucket=conf.bucket,
            region=self.config.region,
            key=full_key,
            path=self.build_store_path(bucket_key, object_path),
            expires_in=ttl,
            store=str(store_id) if store_id is not None else None,
        )

    def generate_bigfile_access_grant(
        self,
        store: "models.BigFileStore",
        *,
        expires_in: int | None = None,
    ) -> base_models.BigFileAccessGrant:
        """Build a big file read access grant.

        Args:
            store: Big file store to grant access to.
            expires_in: Optional credential lifetime override in seconds.

        Returns:
            Temporary credentials scoped to reading the big file object.
        """
        object_path = store.key
        store_id = str(store.pk) if store.pk is not None else None
        conf = self.get_bucket_config("bigfile")
        ttl = self._session_duration(expires_in)
        access_key, secret_key, session_token = self._issue_temporary_credentials(
            "bigfile", object_path, "read", ttl
        )
        full_key = self.build_object_key("bigfile", object_path)
        return base_models.BigFileAccessGrant(
            access_key=access_key,
            secret_key=secret_key,
            session_token=session_token,
            bucket=conf.bucket,
            region=self.config.region,
            key=full_key,
            path=self.build_store_path("bigfile", object_path),
            expires_in=ttl,
            store=str(store_id) if store_id is not None else None,
        )

    def generate_media_access_grant(
        self,
        store: "models.MediaStore",
        *,
        expires_in: int | None = None,
    ) -> base_models.MediaAccessGrant:
        """Build a media read access grant.

        Args:
            store: Media store to grant access to.
            expires_in: Optional credential lifetime override in seconds.

        Returns:
            Temporary credentials scoped to reading the media object.
        """
        object_path = store.key
        store_id = str(store.pk) if store.pk is not None else None
        conf = self.get_bucket_config("media")
        ttl = self._session_duration(expires_in)
        access_key, secret_key, session_token = self._issue_temporary_credentials(
            "media", object_path, "read", ttl
        )
        full_key = self.build_object_key("media", object_path)
        return base_models.MediaAccessGrant(
            access_key=access_key,
            secret_key=secret_key,
            session_token=session_token,
            region=self.config.region,
            bucket=conf.bucket,
            key=full_key,
            path=self.build_store_path("media", object_path),
            expires_in=ttl,
            store=str(store_id) if store_id is not None else None,
        )

    def generate_general_media_access_grant(
        self,
        organization_id: int,
        user_id: int,
        expires_in: int | None = None,
    ) -> base_models.GeneralMediaAccessGrant:
        """Build a media read access grant.

        Args:
            store: Media store to grant access to.
            expires_in: Optional credential lifetime override in seconds.

        Returns:
            Temporary credentials scoped to reading the media object.
        """
        conf = self.get_bucket_config("media")
        ttl = self._session_duration(expires_in)
        access_key, secret_key, session_token = (
            self._issue_temporary_user_access_credentials(
                "media", organization_id, user_id, ttl
            )
        )
        return base_models.GeneralMediaAccessGrant(
            access_key=access_key,
            secret_key=secret_key,
            session_token=session_token,
            region=self.config.region,
            bucket=conf.bucket,
            prefix=self.organization_prefix("media", organization_id),
            expires_in=ttl,
        )

    def generate_general_parquet_access_grant(
        self,
        organization_id: int,
        user_id: int,
        expires_in: int | None = None,
    ) -> base_models.GeneralParquetAccessGrant:
        """Build a media read access grant.

        Args:
            store: Media store to grant access to.
            expires_in: Optional credential lifetime override in seconds.

        Returns:
            Temporary credentials scoped to reading the media object.
        """
        conf = self.get_bucket_config("parquet")
        ttl = self._session_duration(expires_in)
        access_key, secret_key, session_token = (
            self._issue_temporary_user_access_credentials(
                "parquet", organization_id, user_id, ttl
            )
        )
        return base_models.GeneralParquetAccessGrant(
            access_key=access_key,
            secret_key=secret_key,
            session_token=session_token,
            region=self.config.region,
            bucket=conf.bucket,
            prefix=self.organization_prefix("parquet", organization_id),
            expires_in=ttl,
        )

    def generate_general_zarr_access_grant(
        self,
        organization_id: int,
        user_id: int,
        expires_in: int | None = None,
    ) -> base_models.GeneralZarrAccessGrant:
        """Build a media read access grant.

        Args:
            store: Media store to grant access to.
            expires_in: Optional credential lifetime override in seconds.

        Returns:
            Temporary credentials scoped to reading the media object.
        """
        conf = self.get_bucket_config("zarr")
        ttl = self._session_duration(expires_in)
        access_key, secret_key, session_token = (
            self._issue_temporary_user_access_credentials(
                "zarr", organization_id, user_id, ttl
            )
        )
        return base_models.GeneralZarrAccessGrant(
            access_key=access_key,
            secret_key=secret_key,
            session_token=session_token,
            region=self.config.region,
            bucket=conf.bucket,
            prefix=self.organization_prefix("zarr", organization_id),
            expires_in=ttl,
        )

    def generate_zarr_access_grant(
        self,
        store: "models.ZarrStore",
        *,
        expires_in: int | None = None,
    ) -> base_models.ZarrAccessGrant:
        """Build a Zarr read access grant.

        Args:
            store: Zarr store to grant access to.
            expires_in: Optional credential lifetime override in seconds.

        Returns:
            Temporary credentials scoped to reading the Zarr prefix.
        """
        object_path = store.key
        store_id = str(store.pk) if store.pk is not None else None
        conf = self.get_bucket_config("zarr")
        ttl = self._session_duration(expires_in)
        access_key, secret_key, session_token = self._issue_temporary_credentials(
            "zarr", object_path, "read", ttl
        )
        full_key = self.build_object_key("zarr", object_path)
        return base_models.ZarrAccessGrant(
            access_key=access_key,
            secret_key=secret_key,
            session_token=session_token,
            bucket=conf.bucket,
            region=self.config.region,
            key=full_key,
            path=self.build_store_path("zarr", object_path),
            expires_in=ttl,
            store=str(store_id) if store_id is not None else None,
        )

    def generate_parquet_access_grant(
        self,
        store: "models.ParquetStore",
        *,
        expires_in: int | None = None,
    ) -> base_models.ParquetAccessGrant:
        """Build a parquet read access grant.

        Args:
            store: Parquet store to grant access to.
            expires_in: Optional credential lifetime override in seconds.

        Returns:
            Temporary credentials scoped to reading the parquet object.
        """
        object_path = store.key
        store_id = str(store.pk) if store.pk is not None else None
        conf = self.get_bucket_config("parquet")
        ttl = self._session_duration(expires_in)
        access_key, secret_key, session_token = self._issue_temporary_credentials(
            "parquet", object_path, "read", ttl
        )
        full_key = self.build_object_key("parquet", object_path)
        return base_models.ParquetAccessGrant(
            access_key=access_key,
            secret_key=secret_key,
            session_token=session_token,
            bucket=conf.bucket,
            region=self.config.region,
            key=full_key,
            path=self.build_store_path("parquet", object_path),
            expires_in=ttl,
            store=str(store_id) if store_id is not None else None,
        )

    def put_file(
        self,
        bucket_key: str,
        object_path: str,
        payload: bytes,
        content_type: str | None = None,
    ) -> None:
        """Upload a single object with service credentials.

        Args:
            bucket_key: Logical datalayer store type.
            object_path: Store-relative object key.
            payload: File bytes to upload.
            content_type: Optional MIME type for the object.
        """
        conf = self.get_bucket_config(bucket_key)
        self._s3.put_object(
            Bucket=conf.bucket,
            Key=self.build_object_key(bucket_key, object_path),
            Body=payload,
            ContentType=content_type or "application/octet-stream",
            # Verified on arrival and read back by a digest, so the payload is not hashed again.
            ChecksumAlgorithm="SHA256",
        )

    def read_object(
        self, bucket_key: str, object_path: str, *, max_bytes: int | None = None
    ) -> bytes:
        """Read a single object with service credentials, for a server-side import of an upload.

        Args:
            bucket_key: Logical datalayer store type.
            object_path: Store-relative object key.
            max_bytes: Read at most this many bytes. A caller that refuses objects over a limit
                passes ``limit + 1``, so an object that grew after its size was checked still
                cannot make the server read all of it.

        Returns:
            The object's bytes, or its first ``max_bytes`` of them.

        Raises:
            FileNotFoundError: If there is no object at the key.
        """
        conf = self.get_bucket_config(bucket_key)
        key = self.build_object_key(bucket_key, object_path)
        try:
            body = self._s3.get_object(Bucket=conf.bucket, Key=key)["Body"]
        except Exception as exc:
            raise FileNotFoundError(
                f"No object at s3://{conf.bucket}/{key}, so there is nothing to read. Finish the upload first."
            ) from exc
        return body.read(max_bytes) if max_bytes is not None else body.read()

    def read_object_range(
        self, bucket_key: str, object_path: str, start: int, length: int
    ) -> bytes:
        """``length`` bytes of an object from ``start``, without fetching the rest; fewer when it ends first.

        Raises:
            FileNotFoundError: If there is no object at the key.
        """
        if length <= 0:
            return b""
        conf = self.get_bucket_config(bucket_key)
        key = self.build_object_key(bucket_key, object_path)
        try:
            response = self._s3.get_object(
                Bucket=conf.bucket, Key=key, Range=f"bytes={start}-{start + length - 1}"
            )
        except Exception as exc:
            raise FileNotFoundError(
                f"No object at s3://{conf.bucket}/{key}, so there is nothing to read. Finish the upload first."
            ) from exc
        return response["Body"].read()

    def object_sha256(self, bucket_key: str, object_path: str) -> str:
        """``sha256:`` and the hex digest of an object's exact bytes, streamed in constant memory.

        Raises:
            FileNotFoundError: If there is no object at the key.
        """
        import hashlib

        conf = self.get_bucket_config(bucket_key)
        key = self.build_object_key(bucket_key, object_path)
        try:
            body = self._s3.get_object(Bucket=conf.bucket, Key=key)["Body"]
        except Exception as exc:
            raise FileNotFoundError(
                f"No object at s3://{conf.bucket}/{key}, so there is nothing to hash."
            ) from exc
        digest = hashlib.sha256()
        for chunk in body.iter_chunks(chunk_size=1024 * 1024):
            digest.update(chunk)
        return "sha256:" + digest.hexdigest()

    def list_store_objects(
        self, bucket_key: str, object_path: str, *, prefix: bool
    ) -> "list[ListedObject]":
        """Every object of a store, as the object store lists it: key below the store's key, size, ETag, LastModified.

        A single-object store lists its one object under the key ``""``, or nothing.
        """
        conf = self.get_bucket_config(bucket_key)
        key = self.build_object_key(bucket_key, object_path)
        root = key.rstrip("/") + "/" if prefix else key
        found: list[ListedObject] = []
        paginator = self._s3.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=conf.bucket, Prefix=root):
            for item in page.get("Contents", []):
                name, modified = item.get("Key"), item.get("LastModified")
                if name is None or (not prefix and name != key):
                    continue
                if modified is None:
                    raise ValueError(
                        f"The listing gave s3://{conf.bucket}/{name} no LastModified, so a change to it could not be seen."
                    )
                found.append(
                    ListedObject(
                        key=name[len(root) :] if prefix else "",
                        size=item.get("Size", 0),
                        etag=item.get("ETag", "").strip('"'),
                        last_modified=modified,
                    )
                )
        return found

    def head_objects(
        self, bucket_key: str, object_path: str, keys: "list[str]", *, prefix: bool
    ) -> "dict[str, ObjectHead]":
        """The verified SHA-256 checksum, size and LastModified of each of ``keys``, HEADed in parallel.

        Only SHA-256 is read: an SDK that checksummed with CRC32 or CRC64 by default says
        nothing about the digest, and the object is hashed instead.

        Raises:
            FileNotFoundError: If an object is gone.
        """
        conf = self.get_bucket_config(bucket_key)
        root = self.build_object_key(bucket_key, object_path)

        def head(relative: str) -> "tuple[str, ObjectHead]":
            name = root.rstrip("/") + "/" + relative if prefix else root
            try:
                response = self._s3.head_object(
                    Bucket=conf.bucket, Key=name, ChecksumMode="ENABLED"
                )
            except Exception as exc:
                raise FileNotFoundError(
                    f"No object at s3://{conf.bucket}/{name}, so it has no checksum."
                ) from exc
            return relative, ObjectHead(
                checksum_sha256=response.get("ChecksumSHA256"),
                size=response["ContentLength"],
                last_modified=response["LastModified"],
            )

        if len(keys) <= 1:
            return dict(head(relative) for relative in keys)
        with ThreadPoolExecutor(min(HEAD_CONCURRENCY, len(keys))) as pool:
            return dict(pool.map(head, keys))

    def object_digests(
        self,
        bucket_key: str,
        object_path: str,
        sizes: "dict[str, int]",
        *,
        prefix: bool,
    ) -> "dict[str, str]":
        """The digest of each object in ``sizes`` (key below the store's key -> size), each streamed once, in parallel.

        hashlib and the socket reads release the GIL, so the threads hash at once.
        """
        root = object_path.rstrip("/") + "/" if prefix else object_path

        def digest_of(item: "tuple[str, int]") -> "tuple[str, str]":
            relative, size = item
            return relative, self.object_digest(
                bucket_key, root + relative if prefix else root, size
            )

        if len(sizes) <= 1:
            return dict(digest_of(item) for item in sizes.items())
        with ThreadPoolExecutor(min(HEAD_CONCURRENCY, len(sizes))) as pool:
            return dict(pool.map(digest_of, sizes.items()))

    def object_digest(self, bucket_key: str, object_path: str, size: int) -> str:
        """The digest (:mod:`arkitekt_datalayer.digest`) of an object of ``size`` bytes, streamed once in constant memory.

        Raises:
            FileNotFoundError: If there is no object at the key.
            ValueError: If the object is not ``size`` bytes.
        """
        conf = self.get_bucket_config(bucket_key)
        key = self.build_object_key(bucket_key, object_path)
        try:
            body = self._s3.get_object(Bucket=conf.bucket, Key=key)["Body"]
        except Exception as exc:
            raise FileNotFoundError(
                f"No object at s3://{conf.bucket}/{key}, so there is nothing to hash."
            ) from exc
        hasher = CompositeHasher(size)
        for chunk in body.iter_chunks(chunk_size=1024 * 1024):
            hasher.update(chunk)
        return hasher.hexdigest()

    def store_bytes(
        self,
        model_class: type[StoreModel],
        organization_id: int,
        payload: bytes,
        *,
        creator_id: int | None = None,
        original_file_name: str | None = None,
        content_type: str | None = None,
    ) -> StoreModel:
        """Write ``payload`` with service credentials and return its finished store.

        For bytes the server produces itself (a fetched mail, a rendered snapshot) rather than
        bytes a client uploads through a grant, so there is no grant and no quota check. The
        object is written first and the store finished through its own ``fill_info``, exactly
        as an upload is, so a kulisse model written this way is read and checked too. A store
        that refuses its bytes is deleted, bytes and row, and the refusal raised. Only for
        single-object stores -- a prefix store is a tree a writer lays out, not one payload.

        Raises:
            ValueError: If ``model_class`` is a prefix store, or its ``fill_info`` refuses the bytes.
        """
        if model_class.is_prefix:
            raise ValueError(
                f"{model_class.__name__} is a prefix store, so it cannot be written as one object."
            )
        bucket_key = model_class.bucket_key
        key = self._new_key(organization_id)
        self.put_file(bucket_key, key, payload, content_type)
        store = model_class.objects.create(
            organization_id=organization_id,
            creator_id=creator_id,
            key=key,
            bucket=bucket_key,
            path=self.build_store_path(bucket_key, key),
            original_file_name=original_file_name[:1000]
            if original_file_name
            else None,
            content_type=content_type[:255] if content_type else None,
        )
        try:
            store.fill_info(self)
        except Exception:
            store.delete()
            raise
        return cast(StoreModel, store)

    def delete_object(self, bucket_key: str, object_path: str) -> None:
        """Delete a single object with service credentials.

        Only correct for stores whose key names one object. A zarr key is a *prefix* and
        S3 answers `DeleteObject` on a prefix with a 204 having deleted nothing, so use
        :meth:`delete_prefix` for those -- or let `DatalayerStore.delete` choose.

        Args:
            bucket_key: Logical datalayer store type.
            object_path: Store-relative object key.
        """
        conf = self.get_bucket_config(bucket_key)
        self._s3.delete_object(
            Bucket=conf.bucket,
            Key=self.build_object_key(bucket_key, object_path),
        )

    def measure_prefix_bytes(self, bucket_key: str, object_path: str) -> int:
        """Sum the sizes of every object under a prefix.

        The listing half of :meth:`delete_prefix` without the deleting half, and paginated for
        the same reason: a 100k-chunk array is ~100 round trips, not 100k. An absent prefix
        measures 0 rather than raising, so an unfinished or already-purged store reports the
        truth instead of an error.

        Args:
            bucket_key: Logical datalayer store type.
            object_path: Store-relative prefix.

        Returns:
            The total size in bytes of everything under the prefix.
        """
        conf = self.get_bucket_config(bucket_key)
        prefix = self.build_object_key(bucket_key, object_path).rstrip("/") + "/"

        total = 0
        paginator = self._s3.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=conf.bucket, Prefix=prefix):
            total += sum(item.get("Size", 0) for item in page.get("Contents", []))
        return total

    def delete_prefix(self, bucket_key: str, object_path: str) -> int:
        """Delete every object under a prefix, and return how many were removed.

        The only way to remove a zarr: its key is a directory holding `zarr.json` and a tree of
        chunk objects, and S3 has no recursive delete. Listing is paginated and deletion is
        batched at the API's limit of 1000 keys per call, so a 100k-chunk array costs ~100
        round trips rather than 100k.

        Idempotent, which is what makes the sweeper safe to re-run: a prefix that is already
        gone lists empty and returns 0.

        Args:
            bucket_key: Logical datalayer store type.
            object_path: Store-relative prefix.

        Returns:
            The number of objects deleted.
        """
        conf = self.get_bucket_config(bucket_key)
        prefix = self.build_object_key(bucket_key, object_path).rstrip("/") + "/"

        deleted = 0
        paginator = self._s3.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=conf.bucket, Prefix=prefix):
            keys: list[ObjectIdentifierTypeDef] = [
                {"Key": item["Key"]}
                for item in page.get("Contents", [])
                if "Key" in item
            ]
            if not keys:
                continue
            for start in range(0, len(keys), 1000):
                batch: DeleteTypeDef = {
                    "Objects": keys[start : start + 1000],
                    "Quiet": True,
                }
                self._s3.delete_objects(Bucket=conf.bucket, Delete=batch)
            deleted += len(keys)

        # A store written as a bare object at the prefix itself (no trailing slash) would be
        # missed by the listing above, so clear it too. Deleting an absent key is a no-op.
        self.delete_object(bucket_key, object_path)
        return deleted

    def object_keys(
        self, bucket_key: str, object_path: str, *, prefix: bool
    ) -> Iterator[str]:
        """Every full key a store holds: its one object, or everything under its prefix."""
        conf = self.get_bucket_config(bucket_key)
        full = self.build_object_key(bucket_key, object_path)
        if not prefix:
            yield full
            return
        paginator = self._s3.get_paginator("list_objects_v2")
        for page in paginator.paginate(
            Bucket=conf.bucket, Prefix=full.rstrip("/") + "/"
        ):
            for item in page.get("Contents", []):
                if "Key" in item:
                    yield item["Key"]

    def restyle_objects(
        self, bucket_key: str, object_path: str, *, prefix: bool, storage_class: str
    ) -> int:
        """Rewrite a store's objects in place into ``storage_class``, and return how many."""
        bucket = self.get_bucket_config(bucket_key).bucket
        moved = 0
        for key in self.object_keys(bucket_key, object_path, prefix=prefix):
            # The managed copy: multipart past 5 GB, where a plain CopyObject is refused.
            self._s3.copy(
                {"Bucket": bucket, "Key": key},
                bucket,
                key,
                ExtraArgs={"StorageClass": storage_class, "MetadataDirective": "COPY"},
            )
            moved += 1
        return moved

    def restore_objects(
        self, bucket_key: str, object_path: str, *, prefix: bool, days: int, speed: str
    ) -> int:
        """Ask for a readable copy of each of a store's frozen objects; return how many were asked."""
        bucket = self.get_bucket_config(bucket_key).bucket
        asked = 0
        for key in self.object_keys(bucket_key, object_path, prefix=prefix):
            try:
                self._s3.restore_object(
                    Bucket=bucket,
                    Key=key,
                    RestoreRequest={
                        "Days": days,
                        "GlacierJobParameters": {"Tier": speed},  # type: ignore[typeddict-item] -- a str the config names
                    },
                )
                asked += 1
            except ClientError as error:
                # Asked already, or not frozen: nothing to ask for.
                code = error.response.get("Error", {}).get("Code")
                if code not in ("RestoreAlreadyInProgress", "InvalidObjectState"):
                    raise
        return asked

    def readable_until(
        self, bucket_key: str, object_path: str, *, prefix: bool
    ) -> datetime.datetime | None:
        """Until when every object of a store is readable; None while any is still frozen."""
        bucket = self.get_bucket_config(bucket_key).bucket
        until = datetime.datetime.max.replace(tzinfo=datetime.UTC)
        for key in self.object_keys(bucket_key, object_path, prefix=prefix):
            head = self._s3.head_object(Bucket=bucket, Key=key)
            this = tier_module.restored_until(cast(dict, head))
            if this is None:
                return None
            until = min(until, this)
        return until

    def abort_incomplete_uploads(
        self, bucket_key: str, object_path: str, *, prefix: bool
    ) -> int:
        """Abort every multipart upload still open at a store's key, and return how many.

        Parts of an unfinished multipart upload are stored and billed, but no listing of the
        bucket shows them -- so :meth:`delete_prefix` and :meth:`delete_object` cannot see,
        let alone remove, what an interrupted upload left behind. Purging a store therefore
        aborts them too. Best effort: an object store that cannot list multipart uploads is
        logged, not fatal, because the bucket's lifecycle rule (:meth:`ensure_lifecycle`) is the
        backstop.

        Args:
            bucket_key: Logical datalayer store type.
            object_path: Store-relative key or prefix.
            prefix: Whether the store is a prefix (abort everything under it) or one object.
        """
        conf = self.get_bucket_config(bucket_key)
        full_key = self.build_object_key(bucket_key, object_path)
        listed = full_key.rstrip("/") + "/" if prefix else full_key
        aborted = 0
        try:
            paginator = self._s3.get_paginator("list_multipart_uploads")
            for page in paginator.paginate(Bucket=conf.bucket, Prefix=listed):
                for upload in page.get("Uploads", []):
                    key, upload_id = upload.get("Key"), upload.get("UploadId")
                    if key is None or upload_id is None:
                        continue
                    if not prefix and key != full_key:
                        continue
                    self._s3.abort_multipart_upload(
                        Bucket=conf.bucket, Key=key, UploadId=upload_id
                    )
                    aborted += 1
        except Exception:
            logger.warning(
                "Could not abort incomplete multipart uploads under %s/%s.",
                conf.bucket,
                listed,
                exc_info=True,
            )
        return aborted

    #: The id of the lifecycle rule this service owns in each bucket. Other rules -- a bucket
    #: may be shared with another service -- are kept as they are.
    LIFECYCLE_RULE_ID = "arkitekt-datalayer-abort-incomplete-multipart"

    def ensure_lifecycle(self, days: int = 1) -> list[str]:
        """Put an ``AbortIncompleteMultipartUpload`` rule on every configured bucket.

        The backstop for parts nobody aborts: a client killed mid-upload whose store is never
        purged, or an object store that cannot list multipart uploads. Merged into the bucket's
        existing rules by id, never replacing them, because a physical bucket can be shared.

        Returns:
            The physical buckets the rule was put on.
        """
        rule: LifecycleRuleTypeDef = {
            "ID": self.LIFECYCLE_RULE_ID,
            "Status": "Enabled",
            "Filter": {"Prefix": ""},
            "AbortIncompleteMultipartUpload": {"DaysAfterInitiation": days},
        }
        buckets = sorted(
            {
                conf.bucket
                for key in (
                    "media",
                    "bigfile",
                    "zarr",
                    "parquet",
                    "fabriks",
                    "konnektion",
                    "kulisse",
                )
                if (conf := getattr(self.config, key)) is not None
            }
        )
        for bucket in buckets:
            try:
                existing = self._s3.get_bucket_lifecycle_configuration(
                    Bucket=bucket
                ).get("Rules", [])
            except Exception:  # noqa: BLE001 - no configuration yet is an error in S3's dialect
                existing = []
            rules: list[LifecycleRuleUnionTypeDef] = [
                existing_rule
                for existing_rule in existing
                if existing_rule.get("ID") != self.LIFECYCLE_RULE_ID
            ]
            rules.append(rule)
            self._s3.put_bucket_lifecycle_configuration(
                Bucket=bucket, LifecycleConfiguration={"Rules": rules}
            )
        return buckets


def load_config() -> DatalayerConfig:
    """The datalayer configuration from ``settings.DATALAYER``; every default when it is unset."""
    return DatalayerConfig(**(getattr(settings, "DATALAYER", None) or {}))


def is_configured() -> bool:
    """Whether this service has a datalayer at all.

    A service may install the app without one: its tables exist, and every grant or write
    raises from :meth:`Datalayer.get_bucket_config` naming the bucket that is missing.
    """
    return bool(getattr(settings, "DATALAYER", None))


GLOBAL_DL = None


def get_current_datalayer() -> Datalayer:
    """Return the request-scoped datalayer instance.

    Returns:
        The datalayer instance currently bound to the active request context.
    """
    global GLOBAL_DL
    if GLOBAL_DL is not None:
        return GLOBAL_DL

    else:
        GLOBAL_DL = Datalayer()
        return GLOBAL_DL
