from django.db import migrations, models


# Null for every season and episode already held — never asked, as against
# asked and found nothing ({}): a season fills in, episodes and all, the next
# time it is opened (tv.services.ensure_season).
class Migration(migrations.Migration):
    dependencies = [
        ("tv", "0024_who_a_peer_s_mark_was_written_for"),
    ]

    operations = [
        migrations.AddField(
            model_name="tvseason",
            name="translations",
            field=models.JSONField(blank=True, null=True, default=None),
        ),
        migrations.AddField(
            model_name="tvepisode",
            name="translations",
            field=models.JSONField(blank=True, null=True, default=None),
        ),
    ]
