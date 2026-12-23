import django.db.models.deletion

from django.conf import settings
from django.db import migrations, models


# Wagtail 8.0 made Page swappable, and only then does its swapper call put
# WAGTAIL_PAGE_MODEL on settings. Wagtail 7.x, still in the supported range,
# leaves it unset, so reading it directly breaks every test under 7.x.
PAGE_MODEL = getattr(settings, "WAGTAIL_PAGE_MODEL", "wagtailcore.Page")


class Migration(migrations.Migration):
    dependencies = [
        ("testapp", "0003_infosnippet"),
        # The same wagtailcore migration testapp's 0001_initial pins. Naming
        # whichever one is newest locally would break the older Wagtail
        # versions in the supported range, which do not have it.
        ("wagtailcore", "0093_uploadedfile"),
    ]

    operations = [
        migrations.CreateModel(
            name="UnlockedPage",
            fields=[
                (
                    "page_ptr",
                    models.OneToOneField(
                        auto_created=True,
                        on_delete=django.db.models.deletion.CASCADE,
                        parent_link=True,
                        primary_key=True,
                        serialize=False,
                        to=PAGE_MODEL,
                    ),
                ),
            ],
            options={
                "abstract": False,
            },
            bases=("wagtailcore.page",),
        ),
    ]
