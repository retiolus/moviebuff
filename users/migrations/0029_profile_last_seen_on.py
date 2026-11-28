"""Note the last day a member used the site, started from the last day they signed in."""

from django.db import migrations, models
from django.db.models import OuterRef, Subquery
from django.db.models.functions import TruncDate


def seen_when_last_signed_in(apps, schema_editor):
    user = apps.get_model("auth", "User")
    signed_in = user.objects.filter(pk=OuterRef("user_id")).values(day=TruncDate("last_login"))
    apps.get_model("users", "UserProfile").objects.filter(user__last_login__isnull=False).update(
        last_seen_on=Subquery(signed_in[:1])
    )


class Migration(migrations.Migration):
    dependencies = [
        ("auth", "0012_alter_user_first_name_max_length"),
        ("users", "0028_watching_clears_watchlist"),
    ]

    operations = [
        migrations.AddField(
            model_name="userprofile",
            name="last_seen_on",
            field=models.DateField(blank=True, null=True),
        ),
        migrations.RunPython(seen_when_last_signed_in, migrations.RunPython.noop),
    ]
