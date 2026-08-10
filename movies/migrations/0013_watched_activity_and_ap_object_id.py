from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ("fedi", "0001_initial"),
        ("movies", "0012_watched_fedi_note_id_watched_fedi_review_uuid"),
    ]

    operations = [
        migrations.RenameField(
            model_name="watched",
            old_name="fedi_note_id",
            new_name="ap_object_id",
        ),
        migrations.AddField(
            model_name="watched",
            name="activity",
            field=models.ForeignKey(
                to="fedi.fediactivity",
                null=True,
                blank=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="watched_entries",
                editable=False,
            ),
        ),
    ]

