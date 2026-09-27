import unicodedata

from django.db import migrations, models

# Copied rather than imported, like the rules of 0048: this has to go on meaning
# what it meant when it ran. See fedi.hashtags.
HASHTAGS_MAX = 500


def _filed_under(note) -> str:
    tags = note.get("tag") if isinstance(note, dict) else None
    if isinstance(tags, dict):
        tags = [tags]
    if not isinstance(tags, list):
        return ""
    keys = []
    for tag in tags:
        if not isinstance(tag, dict) or tag.get("type") != "Hashtag":
            continue
        name = tag.get("name")
        if not isinstance(name, str):
            continue
        key = unicodedata.normalize("NFKC", name).strip().lstrip("#").casefold()
        if not key or any(ch.isspace() for ch in key) or key in keys:
            continue
        if len(" ".join([*keys, key])) + 2 > HASHTAGS_MAX:
            break
        keys.append(key)
    return f" {' '.join(keys)} " if keys else ""


def settle(apps, schema_editor):
    """File every post already held under the hashtags it declares."""
    for model_name in ("FediActivity", "FediRemoteActivity"):
        model = apps.get_model("fedi", model_name)
        touched = []
        for pk, payload in model.objects.values_list("pk", "payload").iterator():
            obj = payload.get("object") if isinstance(payload, dict) else None
            filed = _filed_under(obj)
            if filed:
                touched.append(model(pk=pk, hashtags=filed))
        model.objects.bulk_update(touched, ["hashtags"], batch_size=500)


# The column carries its default in the database as well: a worker still running
# the previous release inserts without naming it.
class Migration(migrations.Migration):
    dependencies = [
        ("fedi", "0048_whether_a_post_is_about_a_title"),
    ]

    operations = [
        migrations.AddField(
            model_name="fediactivity",
            name="hashtags",
            field=models.CharField(blank=True, db_default="", default="", max_length=500),
        ),
        migrations.AddField(
            model_name="fediremoteactivity",
            name="hashtags",
            field=models.CharField(blank=True, db_default="", default="", max_length=500),
        ),
        migrations.RunPython(settle, migrations.RunPython.noop),
    ]
