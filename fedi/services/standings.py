"""The shelves as ActivityPub collections, and the ``Remove`` that empties one.

Only ``Remove`` is emitted, never ``Add``: the entry's ``Create`` is the addition.
"""

from urllib.parse import urlparse
from uuid import uuid4

from django.conf import settings
from django.db import transaction
from django.urls import Resolver404, resolve, reverse

from fedi.audience import OPEN_VISIBILITIES, Visibility, addressed_as
from fedi.models import FediActivity
from fedi.services.domains import published_as
from fedi.services.tv import WIRE_STATES
from fedi.utils import AP_CONTEXT, absolute_url, ap_actor, enqueue_fanout, normalize_ap_id


def shelf_url(username: str, wire_state: str) -> str:
    """The address of one member's shelf, in the wire's own words for it."""
    return absolute_url(reverse("shelf", args=[username, wire_state]))


def remove_payload(actor, *, item_url: str, wire_state: str, visibility: str) -> dict:
    """Build the ``Remove`` saying an item has left one of an actor's shelves.

    ``object`` is the item, never the note; ``target`` is the shelf, which a peer can refetch.
    """
    return {
        "@context": AP_CONTEXT,
        "id": absolute_url(reverse("activity", args=[uuid4()])),
        "type": "Remove",
        "actor": ap_actor(actor),
        "object": item_url,
        "target": shelf_url(actor.user.username, wire_state),
        **addressed_as(visibility, actor.followers_url),
    }


def publish_removal(user, *, item_url: str, wire_state: str, visibility: str):
    """Tell the peers an item has left a shelf, leaving every note where it was.

    Only to whoever the entry was for: telling others reveals it was on a shelf.
    """
    actor = getattr(user, "fediactor", None)
    if not actor or not item_url or not wire_state or visibility == Visibility.DIRECT:
        return None
    visibility = published_as(actor, visibility)
    payload = remove_payload(actor, item_url=item_url, wire_state=wire_state, visibility=visibility)
    activity = FediActivity.objects.create(
        actor=actor,
        ap_id=payload["id"],
        type="Remove",
        payload=payload,
        visibility=visibility,
    )
    profile = getattr(user, "userprofile", None)
    if settings.ACTIVITYPUB_ENABLED and profile and profile.fedi_enabled:
        transaction.on_commit(lambda: enqueue_fanout(activity))
    return activity


def shelf_items(user, shelf_state) -> list[str]:
    """Every address on one of a member's shelves, films and series together; only what anybody
    may read.
    """
    from movies.models import Watched, Watchlist
    from tv.selectors import shelf_subjects

    items = [
        absolute_url(subject.get_absolute_url())
        for subject in shelf_subjects(user, shelf_state, OPEN_VISIBILITIES)
    ]
    if shelf_state == "watchlist":
        films = (
            Watchlist.objects.live()
            .filter(user=user, visibility__in=OPEN_VISIBILITIES)
            .select_related("movie")
        )
        items += [absolute_url(f"/movies/details/{row.movie_id}/") for row in films]
    elif shelf_state == "watched":
        seen = (
            Watched.objects.filter(user=user, visibility__in=OPEN_VISIBILITIES)
            .values_list("movie_id", flat=True)
            .distinct()
        )
        items += [absolute_url(f"/movies/details/{movie_id}/") for movie_id in seen]
    return items


def absorb_removal(remote_actor_id: str, activity: dict) -> int:
    """Take a peer's entry off the shelf it says it has left, keeping what they wrote.

    Only the standing is cleared; an entry that was only a standing goes.
    """
    from tv.models import FediRemoteTvReview, subject_field

    item = _normalized(activity.get("object"))
    wire_state = _shelf_named_by(activity.get("target"))
    if not remote_actor_id or not item or not wire_state:
        return 0
    subject = _subject_at(item)
    if subject is None:
        return 0
    entries = FediRemoteTvReview.objects.filter(
        remote_actor_id=remote_actor_id,
        watch_state=wire_state,
        **{subject_field(subject): subject},
    )
    touched = 0
    for entry in entries:
        if entry.rating is None and not entry.review:
            entry.delete()
        else:
            entry.watch_state = ""
            entry.save(update_fields=["watch_state"])
        touched += 1
    return touched


def _normalized(value) -> str:
    """The id an activity names, written bare or wrapped in the object itself."""
    if isinstance(value, dict):
        value = value.get("id")
    return normalize_ap_id(value) if isinstance(value, str) else ""


def _shelf_named_by(target) -> str:
    """Which shelf a ``Remove`` points at, read from the collection's address."""
    url = _normalized(target)
    tail = url.rstrip("/").rsplit("/", 1)[-1] if url else ""
    return tail if tail in WIRE_STATES else ""


def _route(path: str):
    """Resolve a path against the URL map, restoring the slash an id drops.

    Ids compare without a trailing slash but catalogue addresses end in one.
    """
    for candidate in (path, f"{path}/"):
        try:
            return resolve(candidate)
        except Resolver404:
            continue
    return None


def _subject_at(item_url: str):
    """The local catalogue subject a shelf item's address names, or ``None``, via the URL map.

    Not row matching: a peer's whole library must not cost a walk of the catalogue.
    """
    from tv.models import TvEpisode, TvSeason, TvShow

    if not item_url.startswith(absolute_url("/")):
        return None
    match = _route(urlparse(item_url).path)
    if match is None:
        return None
    if match.url_name == "tv_show":
        return TvShow.objects.filter(pk=match.kwargs["show_id"]).first()
    if match.url_name == "tv_season":
        return TvSeason.objects.filter(
            show_id=match.kwargs["show_id"], season_number=match.kwargs["season_number"]
        ).first()
    if match.url_name == "tv_episode":
        return TvEpisode.objects.filter(pk=match.kwargs["episode_id"]).first()
    return None
