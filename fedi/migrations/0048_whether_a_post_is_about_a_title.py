from django.db import migrations, models

from fedi.utils import normalize_ap_id

# What the two columns are settled from, copied rather than imported: this has
# to go on meaning what it meant when it ran, whatever the live code later
# makes of a note. See fedi.services.topic.
CATALOGUE_TYPES = {"Movie", "TVShow", "TVSeason", "TVEpisode"}
CARRIES_A_POST = {"Create", "Update"}


def _names_a_title(obj) -> bool:
    if isinstance(obj.get("tv"), dict) or isinstance(obj.get("movie"), dict):
        return True
    tags = obj.get("tag")
    if isinstance(tags, dict):
        tags = [tags]
    if not isinstance(tags, list):
        return False
    return any(
        isinstance(tag, dict)
        and tag.get("type") in CATALOGUE_TYPES
        and isinstance(tag.get("href"), str)
        and tag["href"]
        for tag in tags
    )


def _answered(obj) -> str:
    value = obj.get("inReplyTo")
    if isinstance(value, dict):
        value = value.get("id")
    return normalize_ap_id(value) if isinstance(value, str) and value else ""


def settle(apps, schema_editor):
    """Say, for every post already held, whether it is about a film or a series.

    Itself, or through the post it answers, however far up — so the rows are
    read all at once and the answer is carried down until nothing changes.
    """
    reply_model = apps.get_model("fedi", "FediReply")
    thread_of = dict(
        reply_model.objects.filter(deleted_at__isnull=True).values_list("ap_id", "parent_note_id")
    )

    rows = {}  # (model name, pk) -> [object_id, answers, about, counts as a post]
    for model_name in ("FediRemoteActivity", "FediActivity"):
        model = apps.get_model("fedi", model_name)
        fields = ["pk", "object_id", "type", "payload"]
        if model_name == "FediActivity":
            fields.append("deleted_at")
        else:
            # A peer's post already filed under one of our titles.
            fields += ["movie_id", "show_id"]
        for values in model.objects.values(*fields).iterator():
            payload = values["payload"] if isinstance(values["payload"], dict) else {}
            obj = payload.get("object")
            obj = obj if isinstance(obj, dict) else {}
            rows[(model_name, values["pk"])] = [
                values["object_id"],
                _answered(obj),
                bool(values.get("movie_id") or values.get("show_id")) or _names_a_title(obj),
                values["type"] in CARRIES_A_POST and not values.get("deleted_at"),
            ]

    about = {row[0] for row in rows.values() if row[2] and row[3] and row[0]}
    changed = True
    while changed:
        changed = False
        for row in rows.values():
            if row[2] or not row[1]:
                continue
            if row[1] in about or thread_of.get(row[1]) in about:
                row[2] = changed = True
                if row[3] and row[0]:
                    about.add(row[0])

    for model_name in ("FediRemoteActivity", "FediActivity"):
        model = apps.get_model("fedi", model_name)
        touched = [
            model(pk=pk, answers=row[1], about_a_title=row[2])
            for (name, pk), row in rows.items()
            if name == model_name and (row[1] or row[2])
        ]
        model.objects.bulk_update(touched, ["answers", "about_a_title"], batch_size=500)


# The columns carry their default in the database as well: code that predates
# them — a worker still running while the release goes out — inserts without
# naming them.
class Migration(migrations.Migration):
    dependencies = [
        ("fedi", "0047_one_spelling_for_a_note_address"),
    ]

    operations = [
        migrations.AddField(
            model_name="fediactivity",
            name="answers",
            field=models.CharField(
                blank=True, db_default="", db_index=True, default="", max_length=500
            ),
        ),
        migrations.AddField(
            model_name="fediactivity",
            name="about_a_title",
            field=models.BooleanField(db_default=False, default=False),
        ),
        migrations.AddField(
            model_name="fediremoteactivity",
            name="answers",
            field=models.CharField(
                blank=True, db_default="", db_index=True, default="", max_length=500
            ),
        ),
        migrations.AddField(
            model_name="fediremoteactivity",
            name="about_a_title",
            field=models.BooleanField(db_default=False, default=False),
        ),
        migrations.RunPython(settle, migrations.RunPython.noop),
    ]
