import mimetypes
from uuid import uuid4

from django.conf import settings
from django.db import transaction
from django.db.models.signals import post_delete, post_save, pre_save
from django.dispatch import receiver
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape

from activities.utils import build_activity_content, hashtags_for
from fedi.audience import addressed_as
from fedi.models import FediActivity
from fedi.services.domains import published_as
from fedi.services.movies import (
    ACTION_FIELD,
    ACTION_TO_WIRE,
    WATCHED,
    WATCHLIST,
    movie_tag,
    release_date_of,
)
from fedi.services.notes import (
    hashtag_tags,
    note_collections,
    note_visibility,
    start_over_if_moved,
    withdraw_note,
)
from fedi.services.pieces import attach_pieces
from fedi.services.standings import publish_removal
from fedi.services.tv import WIRE_COMPLETE, WIRE_WISHLIST
from fedi.utils import (
    AP_CONTEXT,
    absolute_url,
    ap_actor,
    enqueue_fanout,
    should_publish_event,
)
from moviebuff.shelf_rows import swept_up_in_a_bigger_deletion

from .models import Watched, Watchlist


def _build_attachment(url, movie=None):
    """Return a list with a single ActivityPub attachment for ``url``."""
    media_type, _ = mimetypes.guess_type(url)
    attachment = {
        "type": "Document",
        "mediaType": media_type or "image/jpeg",
        "url": url,
    }
    if movie:
        attachment["name"] = f"Poster: {movie.title}"
    return [attachment]


def _ensure_note_id(watched):
    """Ensure ``Watched`` has a stable ``ap_object_id`` and return it."""
    if not watched.fedi_review_uuid:
        watched.fedi_review_uuid = uuid4()
    note_id = absolute_url(reverse("note_object", args=[watched.fedi_review_uuid]))
    if watched.ap_object_id != note_id:
        watched.ap_object_id = note_id
    Watched.objects.filter(pk=watched.pk).update(
        fedi_review_uuid=watched.fedi_review_uuid, ap_object_id=watched.ap_object_id
    )
    return note_id


def _upsert_review_note(user, movie, watched):
    actor = getattr(user, "fediactor", None)
    if not actor:
        return None

    start_over_if_moved(user, watched)

    visibility = note_visibility(user, watched)
    addressing = addressed_as(visibility, actor.followers_url)
    note_id = _ensure_note_id(watched)
    content = build_activity_content(watched)
    now = timezone.now().isoformat()
    note = {
        "id": note_id,
        "type": "Note",
        "attributedTo": actor.actor_id,
        "url": note_id,
        **addressing,
        "content": content,
        "published": now,
    }
    if movie:
        movie_obj = {}
        if movie.tmdb_id is not None:
            movie_obj["tmdb_id"] = movie.tmdb_id
        if movie.imdb_id:
            movie_obj["imdb_id"] = movie.imdb_id
        if movie_obj:
            # ActivityStreams 2.0 § 3.3 allows custom extension properties
            note["movie"] = movie_obj
        # The identifiers above only resolve for a peer reading the same
        # catalogues; this points at the movie itself, which anyone can fetch.
        # The words the sentence ends on are declared beside it, or a server
        # that files posts by word has nothing to file this one under.
        note["tag"] = [
            movie_tag(movie),
            *hashtag_tags(hashtags_for("Movie", watched=True, rating=watched.rating)),
        ]
    # What the note is a record of, said outright. The sentence in ``content``
    # says it too, but only in English and only to a reader, and a peer should
    # not have to parse prose to know it is looking at a viewing.
    note[ACTION_FIELD] = WATCHED
    if watched.watched_date:
        # ActivityStreams 2.0 §4.5: when the viewing being described happened.
        #
        # Localised first, because the offset it is written with is what tells a
        # reader which day this was. The same instant reads as two different days
        # depending on where it came from: a viewing just logged still carries the
        # member's own zone, while the same row read back from the database wears
        # UTC — so a viewing logged at half past midnight was published as that
        # day and silently republished as the one before it the moment an import
        # came along and filled in its grade.
        note["startTime"] = timezone.localtime(watched.watched_date).isoformat()
    if watched.rating is not None:
        # ActivityStreams 2.0 §5 allows custom extension properties
        note["rating"] = watched.rating
    if watched.review:
        # ActivityStreams 2.0 §5 allows custom extension properties
        note["review"] = watched.review
        if watched.spoiler:
            # The content warning every Mastodon-like server folds a post under,
            # naming the film it spoils as the sentence does, by title and year,
            # so a reader who has seen it can open it.
            released = release_date_of(movie)
            year = released.year if released else None
            note["summary"] = (
                f"Spoiler: {movie.title} ({year})" if year else f"Spoiler: {movie.title}"
            )
            note["sensitive"] = True
    if movie.poster_url_card:
        note["attachment"] = _build_attachment(movie.poster_url_card, movie)

    note.update(note_collections(watched.fedi_review_uuid))

    is_update = watched.activity is not None
    activity_id = absolute_url(reverse("activity", args=[uuid4()]))
    activity_type = "Update" if is_update else "Create"
    payload = {
        "@context": AP_CONTEXT,
        "id": activity_id,
        "type": activity_type,
        "actor": ap_actor(actor),
        **addressing,
        "object": note,
        "published": now,
    }

    if is_update:
        note["published"] = watched.activity.payload.get("object", {}).get("published", now)
        note["updated"] = now
        payload["published"] = watched.activity.payload.get("published", now)
        payload["updated"] = now

    # After the times are settled and before the payload is stored: a piece
    # wears the note's own published and updated, and a catalogue keeps the
    # newest of two marks by comparing them.
    attach_pieces(note, ACTION_TO_WIRE[WATCHED])

    if is_update:
        act = watched.activity
        act.ap_id = activity_id
        act.type = activity_type
        act.payload = payload
        # Only a note still standing, for the same readers, is edited in place:
        # :func:`fedi.services.notes.start_over_if_moved` sent every other to a new one.
        act.save(update_fields=["ap_id", "type", "payload", "updated_at"])
    else:
        act = FediActivity.objects.create(
            actor=actor,
            ap_id=activity_id,
            type=activity_type,
            payload=payload,
            visibility=visibility,
            narrowed_by_limit=visibility != watched.visibility,
        )
        watched.activity = act
        Watched.objects.filter(pk=watched.pk).update(activity=act)

    publish = False
    profile = getattr(user, "userprofile", None)
    if (
        settings.ACTIVITYPUB_ENABLED
        and profile
        and profile.fedi_enabled
        and profile.fedi_rating_review
    ):
        publish = True

    if publish:
        transaction.on_commit(lambda: enqueue_fanout(act))
    return act


def _create_note(
    user, content, attachment_url=None, kind=None, movie=None, action=None, *, visibility
):
    """Write the note an action produced and return it, or ``None`` if there is none.

    Whether it goes out to followers is a separate question from whether it is
    written: a member with federation off still gets the note, at an address of
    its own, and only the delivery is dropped. The caller keeps the return value
    to remember where the action can be read.
    """
    profile = getattr(user, "userprofile", None)
    if not profile:
        return None
    actor = getattr(user, "fediactor", None)
    if not actor:
        return None

    publish = settings.ACTIVITYPUB_ENABLED and profile.fedi_enabled
    if kind:
        if kind in ("WATCHLIST_ADD", "WATCHLIST_REMOVE") and not profile.fedi_watchlist:
            publish = False
        elif kind == "WATCHED_ENTRY" and not profile.fedi_watched:
            publish = False
        elif kind in ("RATING_UPDATE", "REVIEW_UPDATE") and not profile.fedi_rating_review:
            publish = False
        if publish and movie and not should_publish_event(actor.id, kind, movie.id):
            return None

    now = timezone.now().isoformat()
    activity_uuid = uuid4()
    note_uuid = uuid4()
    activity_id = absolute_url(reverse("activity", args=[activity_uuid]))
    note_id = absolute_url(reverse("note_object", args=[note_uuid]))
    visibility = published_as(actor, visibility)
    addressing = addressed_as(visibility, actor.followers_url)
    note = {
        "id": note_id,
        "type": "Note",
        "attributedTo": actor.actor_id,
        "url": note_id,
        **addressing,
        "content": content,
        "published": now,
    }
    if movie:
        movie_obj = {}
        if movie.tmdb_id is not None:
            movie_obj["tmdb_id"] = movie.tmdb_id
        if movie.imdb_id:
            movie_obj["imdb_id"] = movie.imdb_id
        if movie_obj:
            # ActivityStreams 2.0 § 3.3 allows custom extension properties
            note["movie"] = movie_obj
        note["tag"] = [movie_tag(movie)]
    if action:
        # See ``_upsert_review_note``: what the note records, not left to prose.
        note[ACTION_FIELD] = action
        attach_pieces(note, ACTION_TO_WIRE.get(action, ""))
    if attachment_url:
        note["attachment"] = _build_attachment(attachment_url, movie)

    note.update(note_collections(note_uuid))

    payload = {
        "@context": AP_CONTEXT,
        "id": activity_id,
        "type": "Create",
        "actor": ap_actor(actor),
        **addressing,
        "object": note,
        "published": now,
    }
    activity = FediActivity.objects.create(
        actor=actor, ap_id=activity_id, type="Create", payload=payload, visibility=visibility
    )
    if publish:
        enqueue_fanout(activity)
    return activity


@receiver(post_save, sender=Watchlist)
def watchlist_added(sender, instance, created, **kwargs):
    """Say once that a member means to watch this, and once when it leaves the list.

    Taking a film off the list is a change of shelf and not of sentence, so it
    travels as a ``Remove`` naming the film and the shelf it left, and the note
    stays exactly where it was published. A slip caught inside the correction
    window never reaches here at all: that destroys the row, and the ``Delete``
    goes out through the receiver below. See :mod:`moviebuff.shelf_rows`.
    """
    if not created:
        update_fields = kwargs.get("update_fields")
        if instance.removed_at and update_fields and set(update_fields) == {"removed_at"}:
            publish_removal(
                instance.user,
                item_url=absolute_url(f"/movies/details/{instance.movie_id}/"),
                wire_state=WIRE_WISHLIST,
                visibility=instance.visibility,
            )
        return
    movie = instance.movie
    url = absolute_url(f"/movies/details/{movie.id}/")
    title = escape(movie.title)
    content = f'Added <a href="{url}">{title}</a> to watchlist'
    activity = _create_note(
        instance.user,
        content,
        attachment_url=movie.poster_url_card,
        kind="WATCHLIST_ADD",
        movie=movie,
        action=WATCHLIST,
        visibility=instance.visibility,
    )
    note_id = getattr(activity, "object_id", "")
    if note_id:
        # Written past the model: this runs inside the save that created the
        # row, and saving it again from here would call this back.
        Watchlist.objects.filter(pk=instance.pk).update(ap_object_id=note_id)
        instance.ap_object_id = note_id


@receiver(post_delete, sender=Watchlist)
def watchlist_destroyed(sender, instance, origin=None, **kwargs):
    """Take the note down with a list entry that was a slip.

    Only a destroyed row reaches here — the member changed their mind within the
    hour, or asked outright for the post to go. A film taken off a list they had
    really kept marks the row instead, and fires nothing.
    """
    if swept_up_in_a_bigger_deletion(instance, origin):
        return
    note_id = getattr(instance, "ap_object_id", "")
    if not note_id:
        return
    activity = FediActivity.objects.filter(
        actor=getattr(instance.user, "fediactor", None), payload__object__id=note_id
    ).first()
    if activity is None:
        return
    withdraw_note(instance.user, activity, note_id)


@receiver(pre_save, sender=Watched)
def store_previous_watched(sender, instance, **kwargs):
    if not instance.pk:
        instance._prev_rating = None
        instance._prev_review = ""
        instance._prev_spoiler = False
        instance._prev_date = None
        instance._prev_precision = None
        instance._prev_visibility = None
    else:
        try:
            prev = Watched.objects.get(pk=instance.pk)
            instance._prev_rating = prev.rating
            instance._prev_review = prev.review
            instance._prev_spoiler = prev.spoiler
            instance._prev_date = prev.watched_date
            instance._prev_precision = prev.watched_precision
            instance._prev_visibility = prev.visibility
        except Watched.DoesNotExist:
            instance._prev_rating = None
            instance._prev_review = ""
            instance._prev_spoiler = False
            instance._prev_date = None
            instance._prev_precision = None
            instance._prev_visibility = None


@receiver(post_save, sender=Watched)
def watched_events(sender, instance, created, **kwargs):
    update_fields = kwargs.get("update_fields")
    if instance.removed_at and update_fields and set(update_fields) == {"removed_at"}:
        # Taken back, not rewritten: the note stays where it was published and the
        # peers are told the film has left the watched shelf.
        publish_removal(
            instance.user,
            item_url=absolute_url(f"/movies/details/{instance.movie_id}/"),
            wire_state=WIRE_COMPLETE,
            visibility=instance.visibility,
        )
        return
    movie = instance.movie
    rating_changed = instance.rating != getattr(instance, "_prev_rating", None)
    review_changed = instance.review != getattr(instance, "_prev_review", "")
    # The spoiler box is the warning the note is folded under.
    spoiler_changed = instance.spoiler != getattr(instance, "_prev_spoiler", False)
    # The note names the day the film was seen, in its sentence and in its
    # startTime. Correcting that day and saying nothing leaves every reader —
    # here and on every server the note reached — with the wrong one.
    date_changed = (instance.watched_date, instance.watched_precision) != (
        getattr(instance, "_prev_date", None),
        getattr(instance, "_prev_precision", None),
    )
    # Who may read it moved: the note is withdrawn and written anew for them.
    visibility_changed = instance.visibility != getattr(instance, "_prev_visibility", None)
    if (
        created
        or rating_changed
        or review_changed
        or spoiler_changed
        or date_changed
        or visibility_changed
    ):
        _upsert_review_note(instance.user, movie, instance)


@receiver(post_delete, sender=Watched)
def watched_deleted(sender, instance, origin=None, **kwargs):
    if swept_up_in_a_bigger_deletion(instance, origin):
        return
    withdraw_note(instance.user, getattr(instance, "activity", None), instance.ap_object_id)
