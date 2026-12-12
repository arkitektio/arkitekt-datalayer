from django.apps.registry import Apps
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor

#: The model names of the store kinds; a row records the one whose table holds the rest of it.
KINDS = [
    "bigfilestore",
    "mediastore",
    "zarrstore",
    "parquetstore",
    "fabriksstore",
    "konnektionstore",
    "sparsestore",
    "kulissestore",
]


def kinds_from_tables(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    """Record each row's kind from the kind table that holds it, whatever its content type said."""
    store = apps.get_model("datalayer", "DatalayerStore")
    for kind in KINDS:
        model = apps.get_model("datalayer", kind)
        store.objects.filter(pk__in=model.objects.values("pk")).update(kind=kind)


def content_types_from_kinds(
    apps: Apps, schema_editor: BaseDatabaseSchemaEditor
) -> None:
    """The reverse: point each row back at its kind's content type."""
    store = apps.get_model("datalayer", "DatalayerStore")
    content_type = apps.get_model("contenttypes", "ContentType")
    for kind in KINDS:
        ct, _ = content_type.objects.get_or_create(app_label="datalayer", model=kind)
        store.objects.filter(kind=kind).update(polymorphic_ctype=ct)


class Migration(migrations.Migration):
    dependencies = [
        ("contenttypes", "0002_remove_content_type_name"),
        ("datalayer", "0002_bigfile_digest"),
    ]

    operations = [
        migrations.AddField(
            model_name="datalayerstore",
            name="kind",
            field=models.CharField(
                db_default="",
                default="",
                editable=False,
                help_text="Which kind's table holds the rest of it: the kind's model name, set on save",
                max_length=100,
            ),
        ),
        migrations.RunPython(kinds_from_tables, content_types_from_kinds),
        migrations.RemoveField(model_name="datalayerstore", name="polymorphic_ctype"),
    ]
