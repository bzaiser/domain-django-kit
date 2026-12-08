from django.db import migrations, models


_DEFAULT_AUDIENCES = {
    # Role / scope-specific terms
    "asset": "role",
    "collection": "role",
    "form_inbox": "role",
    "event_billing": "role",
    "page_block": "role",
    "block_anchor": "role",
    "cockpit": "role",
    "print_studio": "role",
    "cta_vs_action": "role",
    "mediathek": "role",
    "branding": "role",
    "ledger": "role",
    # Admin-only terms
    "stammdaten": "admin",
    "scope": "admin",
    "rolle_vs_gruppe": "admin",
    "orphan_cleanup": "admin",
}


def set_default_audiences(apps, schema_editor):
    GlossaryTerm = apps.get_model("domain_kit", "GlossaryTerm")
    for key, audience in _DEFAULT_AUDIENCES.items():
        GlossaryTerm.objects.filter(key=key).update(help_audience=audience)


class Migration(migrations.Migration):

    dependencies = [
        ("domain_kit", "0017_glossaryterm"),
    ]

    operations = [
        migrations.AddField(
            model_name="glossaryterm",
            name="help_audience",
            field=models.CharField(
                choices=[
                    ("all", "Alle Benutzer"),
                    ("role", "Passender Bereich / Fachrolle"),
                    ("admin", "Nur Admins / Vorstand"),
                ],
                db_index=True,
                default="all",
                max_length=16,
            ),
        ),
        migrations.RunPython(set_default_audiences, migrations.RunPython.noop),
    ]
