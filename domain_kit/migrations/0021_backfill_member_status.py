from django.db import migrations


def backfill_member_status(apps, schema_editor):
    Person = apps.get_model("domain_kit", "Person")
    Person.objects.filter(
        membership_status="none",
        roles__name__iexact="Mitglied",
    ).update(membership_status="active")


def noop_reverse(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ("domain_kit", "0020_person_membership_and_sepa"),
    ]

    operations = [
        migrations.RunPython(backfill_member_status, noop_reverse),
    ]
