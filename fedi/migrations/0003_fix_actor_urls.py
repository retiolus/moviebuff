from django.db import migrations


def fix_urls(apps, schema_editor):
    FediActor = apps.get_model("fedi", "FediActor")
    from django.urls import reverse
    from fedi.utils import absolute_url
    for a in FediActor.objects.select_related("user"):
        username = a.user.username
        a.actor_id = absolute_url(reverse("actor", args=[username]))
        a.inbox_url = absolute_url(reverse("inbox", args=[username]))
        a.outbox_url = absolute_url(reverse("outbox", args=[username]))
        a.followers_url = absolute_url(reverse("followers", args=[username]))
        a.save(update_fields=["actor_id","inbox_url","outbox_url","followers_url"])


class Migration(migrations.Migration):
    dependencies = [
        ("fedi", "0002_fedifollower_last_error_and_more"),
    ]

    operations = [migrations.RunPython(fix_urls, migrations.RunPython.noop)]
