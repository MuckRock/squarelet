from django.db import migrations

# Sold before plans had a product, so 0089 gave them no Service; without one
# the revenue dashboard reports them as "Other" and the Sunlight cap skips them.
LEGACY_SUNLIGHT_SLUGS = [
    "sunlight-basic",
    "sunlight-basic-annual",
    "sunlight-premium",
    "sunlight-premium-annual",
]
SUNLIGHT_SERVICE_SLUG = "sunlight-research-desk"


def set_sunlight_service(apps, schema_editor):
    Plan = apps.get_model("organizations", "Plan")
    Service = apps.get_model("services", "Service")
    service = Service.objects.filter(slug=SUNLIGHT_SERVICE_SLUG).first()
    Plan.objects.filter(slug__in=LEGACY_SUNLIGHT_SLUGS, service=None).update(
        service=service
    )


class Migration(migrations.Migration):

    dependencies = [
        ("organizations", "0091_merge_20261110_1559"),
        ("services", "0002_service_marketing_description_service_theme_color"),
    ]

    # Not reversed: which plans had the service before cannot be told apart.
    operations = [migrations.RunPython(set_sunlight_service, migrations.RunPython.noop)]
