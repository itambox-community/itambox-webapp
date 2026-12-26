"""Normalize non-object legacy ``Component.specs`` values to empty objects.

``Component.specs`` is the canonical store for manufacturer and catalogue
specifications and the component detail view renders it structurally. Valid
JSON objects are left untouched so all seed and plugin data survives unchanged;
only legacy rows whose value is not a JSON object (NULL or a bare scalar/list)
are reset to ``{}`` because the renderer requires an object root.

The repair is idempotent: it only selects rows whose value is not a dict, and
the reverse is a documented no-op because the discarded non-object value has no
prior specification semantics to restore.
"""

from django.db import migrations

BATCH_SIZE = 500


def normalize_component_specs(apps, schema_editor):
    component = apps.get_model("inventory", "Component")
    manager = component._base_manager.db_manager(schema_editor.connection.alias)
    invalid_pks = []
    rows = manager.order_by("pk").values_list("pk", "specs").iterator(chunk_size=BATCH_SIZE)
    for pk, specs in rows:
        if isinstance(specs, dict):
            continue
        invalid_pks.append(pk)
        if len(invalid_pks) >= BATCH_SIZE:
            manager.filter(pk__in=invalid_pks).update(specs={})
            invalid_pks = []
    if invalid_pks:
        manager.filter(pk__in=invalid_pks).update(specs={})


def reverse_noop(apps, schema_editor):
    """No-op reverse: the non-object values carried no specifications to restore."""


class Migration(migrations.Migration):
    dependencies = [
        ("inventory", "0002_cross_app_relations"),
    ]

    operations = [
        migrations.RunPython(normalize_component_specs, reverse_noop),
    ]
