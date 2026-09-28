from django.db import migrations, models


# Null for every film already held — never asked, as against asked and found
# nothing ({}): each fills in on its next refresh, which opening its page asks
# for while the column is null (movies.services).
class Migration(migrations.Migration):
    dependencies = [
        ("movies", "0030_movie_releases_per_country"),
    ]

    operations = [
        migrations.AddField(
            model_name="movie",
            name="translations",
            field=models.JSONField(blank=True, null=True, default=None),
        ),
    ]
