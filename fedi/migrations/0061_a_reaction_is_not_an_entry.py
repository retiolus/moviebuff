import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    """Call what an account puts on a post a reaction, and what a peer posts about a title an entry."""

    dependencies = [
        ("fedi", "0060_how_long_a_copy_was_refused"),
        ("movies", "0033_who_may_read_a_film_mark"),
        ("tv", "0029_what_a_series_mark_ticked"),
    ]

    operations = [
        migrations.RenameModel("FediMark", "FediReaction"),
        migrations.RemoveConstraint(model_name="fedireaction", name="uniq_own_mark"),
        migrations.AddConstraint(
            model_name="fedireaction",
            constraint=models.UniqueConstraint(
                fields=["actor", "kind", "object_id"], name="uniq_own_reaction"
            ),
        ),
        migrations.RenameIndex(
            model_name="fedireaction",
            new_name="fedi_fedire_object__14a085_idx",
            old_name="fedi_fedima_object__36a1b1_idx",
        ),
        migrations.AlterField(
            model_name="fedireaction",
            name="activity",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="reactions",
                to="fedi.fediactivity",
            ),
        ),
        migrations.AlterField(
            model_name="fedireaction",
            name="actor",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="reactions",
                to="fedi.fediactor",
            ),
        ),
        migrations.AlterField(
            model_name="fediremoteactivity",
            name="movie",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="remote_entries",
                to="movies.movie",
            ),
        ),
        migrations.AlterField(
            model_name="fediremoteactivity",
            name="show",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="remote_entries",
                to="tv.tvshow",
            ),
        ),
    ]
