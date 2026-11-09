"""The shelves as ActivityPub collections, and the ``Remove`` that empties one.

A note is a sentence somebody said on a day. A shelf is where they stand right
now. Conflating the two is what made every retraction a choice between destroying
history and leaving peers wrong: correcting the state meant deleting the sentence.

So the two travel separately. The note stream is untouched — an entry still
publishes exactly the ``Create`` a peer reads today, carrying its ``watchState``,
which is what NeoDB and Mastodon already understand. What is added is the other
half: each shelf is served as an ``OrderedCollection`` a peer can dereference to
learn the whole of somebody's current standing, and a ``Remove`` says when
something leaves one (ActivityStreams §Remove — actor removes object from target).

Only ``Remove`` is emitted, never a matching ``Add``. The ``Create`` of an entry
already *is* the addition, and it says so in the note it carries; a second
activity for the same event would be the one note too many this codebase refuses
elsewhere. The gap the note stream genuinely cannot express is the retraction,
and that is what this fills.

NeoDB describe their own shelves as add-to and remove-from a collection, so this
is their vocabulary rather than a private dialect. Their ActivityPub surface is
still unannounced, so a peer that ignores a ``Remove`` is no worse off than it is
today: it keeps the last note it read, exactly as now.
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

    ``object`` is the item, never the note: the note stays published and is not
    what moved. ``target`` is the shelf it left, which is also the collection a
    peer can refetch to see the standing this activity describes.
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

    Said to whoever the entry was for, and only to them: telling anyone else that
    something left a shelf tells them it was on it. An entry kept to its author
    was on no shelf anybody else saw, so there is nothing to say.

    Returns the activity, or ``None`` when there is no actor or nothing to say —
    a member with no federated identity retracts an entry exactly as before, and
    nobody hears about either half of it.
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
    """Every address on one of a member's shelves, films and series together.

    One shelf, both catalogues, because that is what a shelf is here: the profile
    stopped having a TV section long ago, and a peer reading somebody's standing
    should not have to know this server keeps two tables.

    Only what anybody may read: the collection is served to whoever asks.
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

    The receiving half of the same idea. A ``Remove`` says where somebody stands
    now; it says nothing about what they said, so their words and their grade are
    left exactly where they are and only the standing is cleared. An entry that was
    nothing *but* a standing has nothing left to be, and goes.

    Returns how many entries were touched — nothing at all when the item is not one
    this server knows, which is the ordinary case for a shelf full of books.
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
            # It only ever said where they stood, and they no longer stand there.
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

    An ActivityPub id is compared with its trailing slash stripped, and the
    catalogue's addresses end in one — so the bare path resolves to nothing and
    every ``Remove`` would quietly find no subject at all.
    """
    for candidate in (path, f"{path}/"):
        try:
            return resolve(candidate)
        except Resolver404:
            continue
    return None


def _subject_at(item_url: str):
    """The local catalogue subject a shelf item's address names, or ``None``.

    Read through the URL map rather than by matching addresses against rows: a
    shelf can hold anything, and a peer's whole library must not cost a walk of
    the catalogue to find the two titles this server happens to know.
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
