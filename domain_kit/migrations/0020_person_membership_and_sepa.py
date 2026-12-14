from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ("domain_kit", "0019_alter_category_purpose_alter_document_topic"),
    ]

    operations = [
        migrations.AddField(
            model_name="person",
            name="account_holder",
            field=models.CharField(blank=True, default="", max_length=140),
        ),
        migrations.AddField(
            model_name="person",
            name="bic",
            field=models.CharField(blank=True, default="", max_length=20),
        ),
        migrations.AddField(
            model_name="person",
            name="custom_fee_amount",
            field=models.DecimalField(blank=True, decimal_places=2, max_digits=10, null=True),
        ),
        migrations.AddField(
            model_name="person",
            name="family_primary_person",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="family_members",
                to="domain_kit.person",
            ),
        ),
        migrations.AddField(
            model_name="person",
            name="iban",
            field=models.CharField(blank=True, default="", max_length=40),
        ),
        migrations.AddField(
            model_name="person",
            name="member_since",
            field=models.DateField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="person",
            name="member_until",
            field=models.DateField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="person",
            name="membership_status",
            field=models.CharField(
                choices=[
                    ("none", "Kein Mitglied"),
                    ("active", "Aktives Mitglied"),
                    ("paused", "Ruhend"),
                    ("former", "Ausgetreten"),
                ],
                db_index=True,
                default="none",
                max_length=20,
            ),
        ),
        migrations.AddField(
            model_name="person",
            name="membership_tariff_slug",
            field=models.CharField(blank=True, db_index=True, default="", max_length=80),
        ),
        migrations.AddField(
            model_name="person",
            name="sepa_mandate_active",
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name="person",
            name="sepa_mandate_date",
            field=models.DateField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="person",
            name="sepa_mandate_ref",
            field=models.CharField(blank=True, default="", max_length=64),
        ),
    ]
