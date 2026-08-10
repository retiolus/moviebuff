from django.db import migrations, models
import django.db.models.deletion


def populate_following_url(apps, schema_editor):
    FediActor = apps.get_model("fedi", "FediActor")
    from django.urls import reverse
    from fedi.utils import absolute_url

    for a in FediActor.objects.select_related("user"):
        username = a.user.username
        a.following_url = absolute_url(reverse("following", args=[username]))
        a.save(update_fields=["following_url"])


class Migration(migrations.Migration):
    dependencies = [
        ("fedi", "0003_fix_actor_urls"),
    ]

    operations = [
        migrations.AddField(
            model_name="fediactor",
            name="following_url",
            field=models.URLField(default=""),
            preserve_default=False,
        ),
        migrations.CreateModel(
            name="FediFollowing",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                ("remote_actor_id", models.URLField()),
                (
                    "state",
                    models.CharField(
                        choices=[("pending", "Pending"), ("accepted", "Accepted")],
                        default="pending",
                        max_length=10,
                    ),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                (
                    "actor",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="following",
                        to="fedi.fediactor",
                    ),
                ),
            ],
        ),
        migrations.RunPython(populate_following_url, migrations.RunPython.noop),
    ]
