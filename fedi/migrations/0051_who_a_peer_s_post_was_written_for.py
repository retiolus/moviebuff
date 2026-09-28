from django.db import migrations, models

# Copied rather than imported, like the rules of 0048: this has to go on meaning
# what it meant when it ran. See fedi.audience.
PUBLIC = {"https://www.w3.org/ns/activitystreams#Public", "as:Public", "Public"}
FIELDS = ("to", "cc", "bto", "bcc", "audience")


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


def _audience(payload) -> str:
    if not isinstance(payload, dict):
        return "direct"
    to_whom = set()
    obj = payload.get("object")
    for part in (payload, obj if isinstance(obj, dict) else {}):
        for name in FIELDS:
            to_whom |= _addresses(part.get(name))
    if not to_whom or to_whom & PUBLIC:
        return "public"
    if any(address.rstrip("/").endswith("/followers") for address in to_whom):
        return "followers"
    return "direct"


def settle(apps, schema_editor):
    """Say, for every peer's post already held, who it was written for."""
    model = apps.get_model("fedi", "FediRemoteActivity")
    by_audience = {"public": [], "followers": []}
    for pk, payload in model.objects.values_list("pk", "payload").iterator():
        audience = _audience(payload)
        if audience in by_audience:
            by_audience[audience].append(pk)
    for audience, pks in by_audience.items():
        for start in range(0, len(pks), 500):
            model.objects.filter(pk__in=pks[start : start + 500]).update(audience=audience)


# The column carries its default in the database as well: a worker still running
# the previous release inserts without naming it, and a post it stores is taken
# for the narrowest audience rather than shown to everyone unasked.
class Migration(migrations.Migration):
    dependencies = [
        ("fedi", "0050_whether_a_peer_s_post_is_listed"),
    ]

    operations = [
        migrations.AddField(
            model_name="fediremoteactivity",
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
