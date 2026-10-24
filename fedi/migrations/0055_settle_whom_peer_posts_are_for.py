from django.db import migrations
from django.db.models import Max

from fedi.utils import normalize_ap_id

# A copy of what ``fedi.audience`` reads, as it stood when this was written: a
# migration must keep meaning what it meant, whatever that module becomes.
PUBLIC = {"https://www.w3.org/ns/activitystreams#Public", "as:Public", "Public"}
FIELDS = ("to", "cc", "bto", "bcc", "audience")


def _addresses(value) -> set:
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


def _addressed(payload) -> set:
    if not isinstance(payload, dict):
        return set()
    found = set()
    obj = payload.get("object")
    for part in (payload, obj if isinstance(obj, dict) else {}):
        for name in FIELDS:
            found |= _addresses(part.get(name))
    return found


def _framed(addresses) -> str:
    named = sorted(addresses - PUBLIC)
    return f" {' '.join(named)} " if named else ""


def _audience(addresses) -> str:
    if not addresses or addresses & PUBLIC:
        return "public"
    if any(address.rstrip("/").endswith("/followers") for address in addresses):
        return "followers"
    return "direct"


def settle(apps, schema_editor):
    """Read who every post already held names, and who what was read off it is for.

    Three things were settled from less than the whole post. The names a post
    is addressed to were never kept beside it. A review took its audience from
    the Note alone, though a peer may address only the activity around it — and
    0053 and tv.0024 filled the column from whichever of a note's posts came
    first, which for an edited note is not the one that stands. An answer read
    the Note alone too. Each is read again here from the newest post about it;
    a review or an answer whose post is not held is left as it was.
    """
    posts = apps.get_model("fedi", "FediRemoteActivity")
    named = []
    for pk, payload in posts.objects.values_list("pk", "payload").iterator():
        framed = _framed(_addressed(payload))
        if framed:
            named.append(posts(pk=pk, addressees=framed))
    posts.objects.bulk_update(named, ["addressees"], batch_size=500)

    newest = posts.objects.exclude(object_id="").values("object_id").annotate(last=Max("id"))
    standing = {
        object_id: (audience, payload)
        for object_id, audience, payload in posts.objects.filter(
            id__in=newest.values("last")
        ).values_list("object_id", "audience", "payload")
    }

    reviews = apps.get_model("fedi", "FediRemoteReview")
    narrowed = [
        reviews(pk=pk, audience=standing[key][0])
        for pk, ap_id, audience in reviews.objects.values_list("pk", "ap_id", "audience")
        if (key := normalize_ap_id(ap_id)) in standing and standing[key][0] != audience
    ]
    reviews.objects.bulk_update(narrowed, ["audience"], batch_size=500)

    answers = apps.get_model("fedi", "FediReply")
    carried = []
    for answer in answers.objects.only("pk", "ap_id", "raw").iterator():
        raw = answer.raw if isinstance(answer.raw, dict) else {}
        held = standing.get(normalize_ap_id(answer.ap_id))
        if held is None or _addressed({"object": raw}):
            continue
        activity = held[1] if isinstance(held[1], dict) else {}
        around = {name: activity[name] for name in FIELDS if activity.get(name)}
        if not around:
            continue
        answer.raw = {**raw, **around}
        addresses = _addressed({"object": answer.raw})
        answer.audience = _audience(addresses)
        answer.addressees = _framed(addresses)
        carried.append(answer)
    answers.objects.bulk_update(carried, ["raw", "audience", "addressees"], batch_size=500)


class Migration(migrations.Migration):
    dependencies = [
        ("fedi", "0054_whom_a_peer_s_post_names"),
    ]

    operations = [
        migrations.RunPython(settle, migrations.RunPython.noop),
    ]
