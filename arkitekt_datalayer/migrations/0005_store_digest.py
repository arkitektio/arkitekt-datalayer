"""Every store kind records a digest: the big-file columns move to the base, and stores get an object manifest.

The big-file columns are renamed first, because a child field may not share a name with its
parent's while both exist. Recorded digests are copied, not recomputed.
"""

import django.db.models.deletion
from django.db import migrations, models

COPY = """
UPDATE datalayer_datalayerstore AS s
SET digest = b.legacy_digest,
    digest_algorithm = b.legacy_digest_algorithm,
    digested_at = b.legacy_digested_at
FROM datalayer_bigfilestore AS b
WHERE b.datalayerstore_ptr_id = s.id AND b.legacy_digest IS NOT NULL
"""

BACK = """
UPDATE datalayer_bigfilestore AS b
SET legacy_digest = s.digest,
    legacy_digest_algorithm = s.digest_algorithm,
    legacy_digested_at = s.digested_at
FROM datalayer_datalayerstore AS s
WHERE b.datalayerstore_ptr_id = s.id
"""


class Migration(migrations.Migration):
    dependencies = [
        ("datalayer", "0004_tiers"),
    ]

    operations = [
        migrations.RenameField("bigfilestore", "digest", "legacy_digest"),
        migrations.RenameField(
            "bigfilestore", "digest_algorithm", "legacy_digest_algorithm"
        ),
        migrations.RenameField("bigfilestore", "digested_at", "legacy_digested_at"),
        migrations.AddField(
            model_name="datalayerstore",
            name="digest",
            field=models.CharField(
                blank=True,
                db_index=True,
                help_text=(
                    "What the bytes are (`digest_algorithm`): an object's SHA-256 composite over parts cut at `digest.part_size_for(size)`, or a prefix store's SHA-256 over its "
                    "manifest. Read off the object store's verified checksums where the upload sent them, hashed here otherwise. Null while owed"
                ),
                max_length=64,
                null=True,
            ),
        ),
        migrations.AddField(
            model_name="datalayerstore",
            name="digest_algorithm",
            field=models.CharField(
                blank=True,
                help_text="How `digest` was computed: `sha256-composite` or `sha256-manifest`",
                max_length=64,
                null=True,
            ),
        ),
        migrations.AddField(
            model_name="datalayerstore",
            name="digested_at",
            field=models.DateTimeField(
                blank=True,
                help_text="When `digest` was recorded. Null while owed",
                null=True,
            ),
        ),
        migrations.AddField(
            model_name="datalayerstore",
            name="digest_newest_at",
            field=models.DateTimeField(
                blank=True,
                help_text="The newest `LastModified` among the hashed objects, on the object store's clock. A later one means an object changed after the digest",
                null=True,
            ),
        ),
        migrations.AddField(
            model_name="datalayerstore",
            name="digest_final_at",
            field=models.DateTimeField(
                blank=True,
                help_text=(
                    "When the digest became final: the upload grant had expired, so nothing can write here any more, and nothing had changed since it was taken. "
                    "Null while it could still change"
                ),
                null=True,
            ),
        ),
        migrations.RunSQL(COPY, BACK),
        migrations.RemoveField("bigfilestore", "legacy_digest"),
        migrations.RemoveField("bigfilestore", "legacy_digest_algorithm"),
        migrations.RemoveField("bigfilestore", "legacy_digested_at"),
        migrations.CreateModel(
            name="ObjectManifest",
            fields=[
                (
                    "store",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        primary_key=True,
                        related_name="object_manifest",
                        serialize=False,
                        to="datalayer.datalayerstore",
                    ),
                ),
                (
                    "entries",
                    models.BinaryField(
                        help_text='zlib over `<key>\\t<size>\\t<etag>\\t<digest>` lines in key order (`digest.encode_manifest`); keys are below the store\'s key, `""` for a single object'
                    ),
                ),
                (
                    "entry_count",
                    models.PositiveIntegerField(help_text="How many objects"),
                ),
            ],
        ),
    ]
