from django.db import migrations, models

# Copied rather than imported, like the rules of 0048: this has to go on meaning
# what it meant when it ran. See fedi.audience; the same rule as 0051, read off
# the note an answer is kept as rather than the activity that carried a post.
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


def _addressed(note) -> set:
    found = set()
    if isinstance(note, dict):
        for name in FIELDS:
            found |= _addresses(note.get(name))
    return found


def _audience(to_whom) -> str:
    if not to_whom or to_whom & PUBLIC:
        return "public"
    if any(address.rstrip("/").endswith("/followers") for address in to_whom):
        return "followers"
    return "direct"


def settle(apps, schema_editor):
    """Say, for every answer already held, who it was written for and whom it names."""
    model = apps.get_model("fedi", "FediReply")
    touched = []
    for pk, raw in model.objects.values_list("pk", "raw").iterator():
        to_whom = _addressed(raw)
        audience = _audience(to_whom)
        named = " ".join(sorted(to_whom - PUBLIC))
        if audience != "direct" or named:
            touched.append(model(pk=pk, audience=audience, addressees=f" {named} " if named else ""))
    model.objects.bulk_update(touched, ["audience", "addressees"], batch_size=500)


# The columns carry their defaults in the database as well: a worker still
# running the previous release stores an answer without naming them, and it is
# taken for the narrowest audience rather than shown to everyone unasked.
class Migration(migrations.Migration):
    dependencies = [
        ("fedi", "0051_who_a_peer_s_post_was_written_for"),
    ]

    operations = [
        migrations.AddField(
            model_name="fedireply",
            name="audience",
            field=models.CharField(
                choices=[("public", "public"), ("followers", "followers"), ("direct", "direct")],
                db_default="direct",
                default="direct",
                max_length=10,
            ),
        ),
        migrations.AddField(
            model_name="fedireply",
            name="addressees",
            field=models.TextField(blank=True, db_default="", default=""),
        ),
        migrations.RunPython(settle, migrations.RunPython.noop),
    ]
