from django.db import migrations, models

from fedi.utils import normalize_ap_id


def settle(apps, schema_editor):
    """Give every review already held the audience of the post it was read from.

    A review keeps no copy of its note, but the post that carried it is held
    too, under the same address, and 0051 said who that was written for. A
    review whose post is no longer held — pruned, or older than the table of
    posts — is taken for public: that is what nearly all of them are, and what
    it was shown as until now.
    """
    posts = apps.get_model("fedi", "FediRemoteActivity")
    written_for = dict(posts.objects.values_list("object_id", "audience"))
    model = apps.get_model("tv", "FediRemoteTvReview")
    touched = [
        model(pk=pk, audience=written_for.get(normalize_ap_id(ap_id), "public"))
        for pk, ap_id in model.objects.values_list("pk", "ap_id").iterator()
    ]
    model.objects.bulk_update(touched, ["audience"], batch_size=500)


# The column carries its default in the database as well: a worker still running
# the previous release stores a review without naming it, and it is taken for
# the narrowest audience rather than shown to everyone unasked.
class Migration(migrations.Migration):
    dependencies = [
        ("tv", "0023_a_series_in_each_language"),
        ("fedi", "0051_who_a_peer_s_post_was_written_for"),
    ]

    operations = [
        migrations.AddField(
            model_name="fediremotetvreview",
            name="audience",
            field=models.CharField(
                choices=[("public", "public"), ("followers", "followers"), ("direct", "direct")],
                db_default="direct",
                default="direct",
                max_length=10,
            ),
        ),
        migrations.RunPython(settle, migrations.RunPython.noop),
    ]
