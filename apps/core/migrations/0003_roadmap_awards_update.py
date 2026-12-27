from django.db import migrations

AWARDS_TITLE = "Hall of Merit awards pages"
AWARDS_NOTE = "implemented — /awards/, yearly ceremonies, position honour rolls and dynamic OG posters"
SCORE_CARDS_TITLE = "Shareable score cards and images"
SCORE_CARDS_NOTE = "award ceremony & honour-roll OG posters implemented; player score cards planned"


def forwards(apps, schema_editor):
    Item = apps.get_model("core", "RoadmapItem")
    alias = schema_editor.connection.alias
    Item.objects.using(alias).get_or_create(
        title=AWARDS_TITLE,
        defaults={
            "section": "product",
            "implemented": True,
            "note": AWARDS_NOTE,
            "sort_order": 60,
        },
    )
    Item.objects.using(alias).filter(title=SCORE_CARDS_TITLE, note="").update(note=SCORE_CARDS_NOTE)


def backwards(apps, schema_editor):
    Item = apps.get_model("core", "RoadmapItem")
    alias = schema_editor.connection.alias
    Item.objects.using(alias).filter(title=AWARDS_TITLE).delete()
    Item.objects.using(alias).filter(title=SCORE_CARDS_TITLE, note=SCORE_CARDS_NOTE).update(note="")


class Migration(migrations.Migration):
    dependencies = [("core", "0002_seed_roadmap")]
    operations = [migrations.RunPython(forwards, backwards)]
