import re
from urllib.parse import urlparse

from django.db import migrations

# Copied rather than imported, as in 0048: this goes on meaning what it meant when it ran.
# See fedi.services.topic.
CARRIES_A_POST = ("Create", "Update")
SPREAD_MAX_DEPTH = 20
EARLIEST_YEAR, LATEST_YEAR = 1900, 2999
_AMBIGUOUS = re.compile(r"[\\@\x00-\x20\x7f]")


def _listed(carried) -> list:
    if isinstance(carried, dict):
        carried = [carried]
    return [item for item in carried if isinstance(item, dict)] if isinstance(carried, list) else []


def _host(address) -> str:
    if not isinstance(address, str) or _AMBIGUOUS.search(address):
        return ""
    try:
        parsed = urlparse(address)
    except ValueError:
        return ""
    return (parsed.hostname or "").lower() if parsed.scheme == "https" else ""


def _is_recap(obj: dict) -> bool:
    shared = obj.get("recap")
    if not isinstance(shared, dict):
        return False
    try:
        year = int(shared.get("year"))
    except (TypeError, ValueError, OverflowError):
        return False
    home = _host(obj.get("id"))
    return bool(home) and EARLIEST_YEAR <= year <= LATEST_YEAR and _host(shared.get("href")) == home


def _our_list_holds_a_title(obj: dict) -> bool:
    for piece in _listed(obj.get("relatedWith")):
        if (
            piece.get("type") == "Shelf"
            and "shelfType" not in piece
            and isinstance(piece.get("id"), str)
        ):
            try:
                return int(piece.get("totalItems") or 0) > 0
            except (TypeError, ValueError, OverflowError):
                return False
    return False


def _object(payload) -> dict:
    obj = payload.get("object") if isinstance(payload, dict) else None
    return obj if isinstance(obj, dict) else {}


def settle(apps, schema_editor):
    """Say that the lists holding a film or a series and the recaps already held are about a
    title, then carry it down to their answers."""
    ours = apps.get_model("fedi", "FediActivity")
    theirs = apps.get_model("fedi", "FediRemoteActivity")
    remote_items = apps.get_model("fedi", "FediRemoteListItem")
    replies = apps.get_model("fedi", "FediReply")
    followings = apps.get_model("fedi", "FediFollowing")
    unsettled = {"about_a_title": False, "type__in": CARRIES_A_POST}
    # A peer's note kept for the member who opened it or was named in it reaches no page
    # (remote_sync._kept_off_every_page): unlisted, by an account nobody here follows.
    followed = set(
        followings.objects.filter(state="accepted").values_list("remote_actor_id", flat=True)
    )

    def kept_off(row) -> bool:
        return "listed" in row and not row["listed"] and row["remote_actor_id"] not in followed

    found = {ours: set(), theirs: set()}
    for model in (ours, theirs):
        candidates = model.objects.filter(**unsettled, payload__object__has_key="recap")
        fields = ["pk", "payload"]
        if model is ours:
            candidates = candidates | model.objects.filter(
                **unsettled, payload__object__has_key="relatedWith"
            )
        else:
            fields += ["listed", "remote_actor_id"]
        for row in candidates.values(*fields).iterator():
            obj = _object(row["payload"])
            if kept_off(row):
                continue
            if _is_recap(obj) or (model is ours and _our_list_holds_a_title(obj)):
                found[model].add(row["pk"])
    titled = (
        remote_items.objects.exclude(movie=None, show=None)
        .values_list("list__remote_actor_id", "list__note_id")
        .distinct()
    )
    for remote_actor_id, note_id in titled:
        carriers = theirs.objects.filter(
            **unsettled, remote_actor_id=remote_actor_id, object_id=note_id
        ).values("pk", "listed", "remote_actor_id")
        found[theirs] |= {row["pk"] for row in carriers if not kept_off(row)}

    frontier = set()
    for model, pks in found.items():
        rows = model.objects.filter(pk__in=pks)
        frontier |= set(rows.exclude(object_id="").values_list("object_id", flat=True))
        rows.update(about_a_title=True)

    seen = set()
    for _ in range(SPREAD_MAX_DEPTH):
        if not frontier:
            break
        seen |= frontier
        answered = frontier | set(
            replies.objects.filter(parent_note_id__in=frontier).values_list("ap_id", flat=True)
        )
        reached = set()
        for model in (theirs, ours):
            unmarked = model.objects.filter(answers__in=answered, about_a_title=False)
            reached |= set(unmarked.values_list("object_id", flat=True))
            unmarked.update(about_a_title=True)
        frontier = reached - seen


class Migration(migrations.Migration):
    dependencies = [
        ("fedi", "0088_erased_account"),
    ]

    operations = [
        migrations.RunPython(settle, migrations.RunPython.noop),
    ]
