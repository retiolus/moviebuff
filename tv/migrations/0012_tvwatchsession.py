"""A run of episodes ticked off in one sitting, and the note it raises.

Written whole rather than generated: the mirror applies a migration within
seconds of it appearing, so nothing may be added to it afterwards.
"""

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models

import tv.models


class Migration(migrations.Migration):
    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("fedi", "0001_initial"),
        ("tv", "0011_tvprogress_derived"),
    ]

    operations = [
        migrations.CreateModel(
            name="TvWatchSession",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("opened_at", models.DateTimeField(auto_now_add=True)),
                ("last_tick_at", models.DateTimeField()),
                ("fedi_review_uuid", models.UUIDField(blank=True, editable=False, null=True)),
                ("ap_object_id", models.URLField(blank=True, default="", editable=False)),
                (
                    "activity",
                    models.ForeignKey(
                        blank=True,
                        editable=False,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to="fedi.fediactivity",
                    ),
                ),
                (
                    "episode",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="+",
                        to="tv.tvepisode",
                    ),
                ),
                (
                    "season",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="+",
                        to="tv.tvseason",
                    ),
                ),
                (
                    "show",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="+",
                        to="tv.tvshow",
                    ),
                ),
                (
                    "series",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="watch_sessions",
                        to="tv.tvshow",
                    ),
                ),
                (
                    "user",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="tv_watch_sessions",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={"ordering": ["-last_tick_at", "-pk"]},
            bases=(tv.models.SubjectMixin, models.Model),
        ),
        migrations.AddField(
            model_name="tvwatch",
            name="session",
            field=models.ForeignKey(
                blank=True,
                editable=False,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="ticks",
                to="tv.tvwatchsession",
            ),
        ),
        migrations.AddConstraint(
            model_name="tvwatchsession",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("episode__isnull", True), ("season__isnull", True), ("show__isnull", False)
                    ),
                    models.Q(
                        ("episode__isnull", True), ("season__isnull", False), ("show__isnull", True)
                    ),
                    models.Q(
                        ("episode__isnull", False), ("season__isnull", True), ("show__isnull", True)
                    ),
                    _connector="OR",
                ),
                name="tv_watch_session_one_subject",
            ),
        ),
        migrations.AddIndex(
            model_name="tvwatchsession",
            index=models.Index(
                fields=["user", "series", "-last_tick_at"], name="tv_tvwatchs_user_id_7b0e0f_idx"
            ),
        ),
    ]
