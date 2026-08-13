"""Say on the row itself which title a peer's mark is about, and when.

A peer's shelves are a page of titles, and until now the only place the title
was written down was inside the note. Reading it back meant opening every
payload the account ever posted to draw a screenful of posters, which is the one
thing the pages here are built not to do.

The columns only. Filling them for what is already stored is the migration after
this one, kept apart on purpose: a column added and a column filled are two
things that can be applied at different times, and were.
"""

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('fedi', '0023_remote_tv_action'),
        ('movies', '0019_movie_genres'),
        ('tv', '0006_tvshow_genres'),
    ]

    operations = [
        migrations.AddField(
            model_name='fediremoteactivity',
            name='marked_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='fediremoteactivity',
            name='movie',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='remote_marks', to='movies.movie'),
        ),
        migrations.AddField(
            model_name='fediremoteactivity',
            name='rating',
            field=models.FloatField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='fediremoteactivity',
            name='show',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='remote_marks', to='tv.tvshow'),
        ),
    ]
