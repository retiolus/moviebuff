from django.db import migrations, models


# Null for every series already held — never asked, as against asked and found
# nothing ({}): each fills in the next time it is read from TMDB, which opening
# its page asks for while the column is null (tv.services).
class Migration(migrations.Migration):
    dependencies = [
        ("tv", "0022_read_the_series_standing_back"),
    ]

    operations = [
        migrations.AddField(
            model_name="tvshow",
            name="translations",
            field=models.JSONField(blank=True, null=True, default=None),
        ),
    ]
