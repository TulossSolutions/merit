from django.db import migrations


ITEMS = [
    ("scoring", "DM, CM, AM, CB, FB, and WB sub-position scoring", False, ""),
    ("scoring", "Post-shot expected goals and goalkeeper goals prevented", False, ""),
    ("scoring", "Expected goals and expected assists enrichment", False, ""),
    ("scoring", "Possession-adjusted defensive statistics", False, ""),
    ("scoring", "Yellow and red card impact on scores", False, ""),
    ("coverage", "Domestic cup support", False, ""),
    ("coverage", "World Cup, Euros, Copa América, AFCON, Asian Cup, Gold Cup and UEFA Nations League support", True,
     "implemented, subject to provider player-stat coverage"),
    ("coverage", "Women's rankings", False, ""),
    ("coverage", "Coach rankings", False, ""),
    ("coverage", "Historical season backfill", True, "resumable batch importer implemented; archive loading in progress"),
    ("coverage", "Participation-weighted trophy contribution", True,
     "verified campaigns, versioned rules and player breakdowns implemented"),
    ("product", "Shareable score cards and images", False, ""),
    ("product", "Team pages", False, ""),
    ("product", "Weekly movers editorial page", False, ""),
    ("product", "Ranking-model backtesting interface", False, ""),
    ("product", "Formula sandbox", False, ""),
    ("infrastructure", "Public JSON API", False, ""),
    ("infrastructure", "Sportmonks runtime adapter", False, ""),
    ("infrastructure", "Webhooks", False, ""),
    ("infrastructure", "Additional runtime provider adapters", False, ""),
]


def seed(apps, schema_editor):
    Item = apps.get_model("core", "RoadmapItem")
    positions = {}
    for section, title, implemented, note in ITEMS:
        positions[section] = positions.get(section, 0) + 10
        Item.objects.using(schema_editor.connection.alias).get_or_create(title=title, defaults={
            "section": section, "implemented": implemented, "note": note, "sort_order": positions[section],
        })


class Migration(migrations.Migration):
    dependencies = [("core", "0001_initial")]
    operations = [migrations.RunPython(seed, migrations.RunPython.noop)]
