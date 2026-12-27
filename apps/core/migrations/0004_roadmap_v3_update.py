from django.db import migrations

UPDATES = (
    (
        "Post-shot expected goals and goalkeeper goals prevented",
        "implemented in v3.0 — goalkeeper goals prevented / 90 active on 2026/27+ Bzzoiro seasons",
    ),
    (
        "Expected goals and expected assists enrichment",
        "implemented in v3.0 — xG/90, G - xG/90 and xA/90 active on 2026/27+ Bzzoiro seasons",
    ),
    (
        "Yellow and red card impact on scores",
        "implemented in v3.0 — disciplinary card points / 90 (yellow=1, red=3) active on 2026/27+ Bzzoiro seasons",
    ),
)


def forwards(apps, schema_editor):
    Item = apps.get_model("core", "RoadmapItem")
    alias = schema_editor.connection.alias
    for title, note in UPDATES:
        Item.objects.using(alias).filter(title=title).update(implemented=True, note=note)


def backwards(apps, schema_editor):
    Item = apps.get_model("core", "RoadmapItem")
    alias = schema_editor.connection.alias
    for title, note in UPDATES:
        Item.objects.using(alias).filter(title=title, note=note).update(implemented=False, note="")


class Migration(migrations.Migration):
    dependencies = [("core", "0003_roadmap_awards_update")]
    operations = [migrations.RunPython(forwards, backwards)]
