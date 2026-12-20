"""A prefix store's digest against the stack's RustFS: read off the store's checksums, and dropped when an object changes."""

import base64
import datetime
import hashlib
import os

import pytest
from authentikate.models import Organization
from botocore.exceptions import ClientError
from django.utils import timezone

from arkitekt_datalayer import digest, models
from arkitekt_datalayer.datalayer import Datalayer


@pytest.fixture
def organization(transactional_db: None) -> Organization:
    return Organization.objects.create(identifier="static_issuer#static_org")


def test_the_object_store_refuses_a_checksum_the_bytes_do_not_have(
    datalayer: Datalayer,
) -> None:
    """Everything a digest reads off a HEAD rests on this: a client cannot make the store record a false checksum."""
    bucket = datalayer.get_bucket_config("zarr").bucket
    key = datalayer.build_object_key("zarr", "lie/c/0")
    claimed = base64.b64encode(hashlib.sha256(b"claimed").digest()).decode()

    with pytest.raises(ClientError):
        datalayer._s3.put_object(
            Bucket=bucket, Key=key, Body=b"real", ChecksumSHA256=claimed
        )

    assert datalayer.list_store_objects("zarr", "lie", prefix=True) == []


def test_a_prefix_store_is_digested_without_reading_it_and_dropped_when_it_changes(
    datalayer: Datalayer, organization: Organization, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(models.DatalayerStore, "inline_digest_bytes", 0)
    objects = {
        "zarr.json": b"{}",
        "c/0/0": os.urandom(1000),
        "c/0/1": os.urandom(2000),
    }
    for name, data in objects.items():
        datalayer.put_file("zarr", f"tree/{name}", data)  # with SHA-256 checksums
    store = models.ZarrStore.objects.create(
        organization=organization,
        key="tree",
        bucket="zarr",
        populated=True,
        upload_expires_at=timezone.now() + datetime.timedelta(hours=1),
    )

    assert store.record_digest(datalayer)
    assert store.digest_algorithm == digest.MANIFEST_ALGORITHM
    assert store.digest == digest.manifest_digest(
        digest.ManifestEntry(name, len(data), "", digest.composite_of_bytes(data))
        for name, data in objects.items()
    )
    assert store.digest_final_at is None  # the grant could still write

    datalayer.put_file("zarr", "tree/c/0/1", b"written after the digest")
    store.upload_expires_at = timezone.now()
    store.save(update_fields=["upload_expires_at"])

    assert store.finalize_digest(datalayer) is False
    store.refresh_from_db()
    assert store.digest is None
    assert not models.ObjectManifest.objects.filter(store_id=store.pk).exists()
