from django.db import migrations, models

# Copied rather than imported, like the rules of 0048: this has to go on meaning
# what it meant when it ran. See fedi.audience.
PUBLIC = {"https://www.w3.org/ns/activitystreams#Public", "as:Public", "Public"}


def _addresses(value):
    if isinstance(value, (str, dict)):
        value = [value]
    if not isinstance(value, list):
        return set()
    found = set()
    for item in value:
        if isinstance(item, dict):
            item = item.get("id")
        if isinstance(item, str):
            found.add(item)
    return found


def _listed(payload) -> bool:
    if not isinstance(payload, dict):
        return False
    addressed = _addresses(payload.get("to"))
    obj = payload.get("object")
    if isinstance(obj, dict):
        addressed |= _addresses(obj.get("to"))
    return bool(addressed & PUBLIC)


def settle(apps, schema_editor):
    """Say, for every peer's post already held, whether its author listed it."""
    model = apps.get_model("fedi", "FediRemoteActivity")
    listed = [
        pk for pk, payload in model.objects.values_list("pk", "payload").iterator() if _listed(payload)
    ]
    for start in range(0, len(listed), 500):
        model.objects.filter(pk__in=listed[start : start + 500]).update(listed=True)


# The column carries its default in the database as well: a worker still running
# the previous release inserts without naming it, and a post it stores is kept
# off the public feeds until it is next saved rather than put on them unasked.
class Migration(migrations.Migration):
    dependencies = [
        ("fedi", "0049_what_a_post_is_filed_under"),
    ]

    operations = [
        migrations.AddField(
            model_name="fediremoteactivity",
            name="listed",
            field=models.BooleanField(db_default=False, default=False),
        ),
        migrations.RunPython(settle, migrations.RunPython.noop),
    ]
