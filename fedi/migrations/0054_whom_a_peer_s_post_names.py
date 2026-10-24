from django.db import migrations, models


# The column carries its default in the database as well: a worker still running
# the previous release stores a post without it, and the post then names nobody
# here, which is the narrowest reading of a direct one.
class Migration(migrations.Migration):
    dependencies = [
        ("fedi", "0053_who_a_peer_s_review_was_written_for"),
    ]

    operations = [
        migrations.AddField(
            model_name="fediremoteactivity",
            name="addressees",
            field=models.TextField(blank=True, db_default="", default=""),
        ),
    ]
