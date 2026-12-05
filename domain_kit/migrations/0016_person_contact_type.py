from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("domain_kit", "0015_person_domain_person_pub_name_idx"),
    ]

    operations = [
        migrations.AddField(
            model_name="person",
            name="contact_type",
            field=models.CharField(
                choices=[("person", "Person"), ("organization", "Organisation / Firma")],
                db_index=True,
                default="person",
                max_length=16,
            ),
        ),
        migrations.AlterField(
            model_name="person",
            name="first_name",
            field=models.CharField(blank=True, default="", max_length=80),
        ),
    ]
