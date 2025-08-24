from django.conf import settings
from django.db.models.signals import post_delete, post_save, pre_save
from django.dispatch import receiver
from django.utils import timezone
from django.utils.html import escape
from django.urls import reverse
from uuid import uuid4

from .models import Watchlist, Watched
from fedi.models import FediActivity
from fedi.utils import absolute_url, enqueue_fanout, should_publish_event
from activities.utils import build_activity_content

PUBLIC = "https://www.w3.org/ns/activitystreams#Public"


def _note_ids_for_watched(user, watched):
    # 1) UUID stable (créé si absent)
    if not watched.fedi_review_uuid:
        watched.fedi_review_uuid = uuid4()
        watched.save(update_fields=["fedi_review_uuid"])
    # 2) Note.id (= URL stable du Note)
    note_id = absolute_url(reverse("note_object", args=[watched.fedi_review_uuid]))
    if watched.fedi_note_id != note_id:
        watched.fedi_note_id = note_id
        watched.save(update_fields=["fedi_note_id"])
    return note_id


def _upsert_review_note(user, movie, watched):
    if not settings.ACTIVITYPUB_ENABLED:
        return None
    profile = getattr(user, "userprofile", None)
    if not profile or not profile.fedi_enabled or not profile.fedi_rating_review:
        return None
    actor = getattr(user, "fediactor", None)
    if not actor:
        return None

    note_id = _note_ids_for_watched(user, watched)

    content = build_activity_content(watched)
    note = {
        "id": note_id,
        "type": "Note",
        "attributedTo": actor.actor_id,
        "url": note_id,
        "to": [PUBLIC],
        "cc": [actor.followers_url],
        "content": content,
    }
    if movie.poster_url_card:
        note["attachment"] = [
            {
                "type": "Image",
                "url": movie.poster_url_card,
                "name": f"Poster: {movie.title}",
            }
        ]

    existing_qs = FediActivity.objects.filter(
        actor=actor, payload__object__id=note_id, deleted_at__isnull=True
    )
    existing_activity = existing_qs.first()
    already_exists = existing_activity is not None
    if already_exists:
        # Update the original Create activity so backfill uses latest content
        payload = existing_activity.payload
        payload["object"] = note
        existing_activity.payload = payload
        existing_activity.save(update_fields=["payload"])
    activity = {
        "@context": ["https://www.w3.org/ns/activitystreams"],
        "id": absolute_url(reverse("activity", args=[uuid4()])),
        "type": "Create" if not already_exists else "Update",
        "actor": actor.actor_id,
        "to": [PUBLIC],
        "cc": [actor.followers_url],
        "object": note,
    }

    act = FediActivity.objects.create(
        actor=actor,
        ap_id=activity["id"],
        type=activity["type"],
        payload=activity,
        visibility="public",
    )
    enqueue_fanout(act)
    return act


def _create_note(user, content, attachment_url=None, kind=None, movie=None):
    if not settings.ACTIVITYPUB_ENABLED:
        return
    profile = getattr(user, "userprofile", None)
    if not profile:
        return
    actor = getattr(user, "fediactor", None)
    if not actor:
        return
    publish = profile.fedi_enabled
    if kind:
        if kind in ("WATCHLIST_ADD", "WATCHLIST_REMOVE") and not profile.fedi_watchlist:
            publish = False
        elif kind == "WATCHED_MARK" and not profile.fedi_watched:
            publish = False
        elif kind in ("RATING_UPDATE", "REVIEW_UPDATE") and not profile.fedi_rating_review:
            publish = False
        if publish and movie and not should_publish_event(actor.id, kind, movie.id):
            return
    activity_uuid = uuid4()
    note_uuid = uuid4()
    activity_id = absolute_url(reverse("activity", args=[activity_uuid]))
    note_id = absolute_url(reverse("note_object", args=[note_uuid]))
    note = {
        "id": note_id,
        "type": "Note",
        "attributedTo": actor.actor_id,
        "url": note_id,
        "to": [PUBLIC],
        "cc": [actor.followers_url],
        "content": content,
    }
    if attachment_url:
        attachment = {"type": "Image", "url": attachment_url}
        if movie:
            attachment["name"] = f"Poster: {movie.title}"
        note["attachment"] = [attachment]

    payload = {
        "@context": ["https://www.w3.org/ns/activitystreams"],
        "id": activity_id,
        "type": "Create",
        "actor": actor.actor_id,
        "to": [PUBLIC],
        "cc": [actor.followers_url],
        "object": note,
    }
    activity = FediActivity.objects.create(
        actor=actor, ap_id=activity_id, type="Create", payload=payload
    )
    if publish:
        enqueue_fanout(activity)


@receiver(post_save, sender=Watchlist)
def watchlist_added(sender, instance, created, **kwargs):
    if not created:
        return
    movie = instance.movie
    url = absolute_url(f"/movies/details/{movie.id}/")
    title = escape(movie.title)
    content = f"added <a href=\"{url}\">{title}</a> to watchlist"
    _create_note(
        instance.user,
        content,
        attachment_url=movie.poster_url_card,
        kind="WATCHLIST_ADD",
        movie=movie,
    )


@receiver(pre_save, sender=Watched)
def store_previous_watched(sender, instance, **kwargs):
    if not instance.pk:
        instance._prev_rating = None
        instance._prev_review = ""
    else:
        try:
            prev = Watched.objects.get(pk=instance.pk)
            instance._prev_rating = prev.rating
            instance._prev_review = prev.review
        except Watched.DoesNotExist:
            instance._prev_rating = None
            instance._prev_review = ""


@receiver(post_save, sender=Watched)
def watched_events(sender, instance, created, **kwargs):
    movie = instance.movie
    rating_changed = instance.rating != getattr(instance, "_prev_rating", None)
    review_changed = instance.review != getattr(instance, "_prev_review", "")
    if created or rating_changed or review_changed:
        _upsert_review_note(instance.user, movie, instance)


@receiver(post_delete, sender=Watched)
def watched_deleted(sender, instance, **kwargs):
    if not settings.ACTIVITYPUB_ENABLED:
        return
    note_id = getattr(instance, "fedi_note_id", None)
    if not note_id:
        return
    profile = getattr(instance.user, "userprofile", None)
    if not profile or not profile.fedi_enabled or not profile.fedi_rating_review:
        return
    actor = getattr(instance.user, "fediactor", None)
    if not actor:
        return

    qs = actor.activities.filter(
        payload__object__id=note_id, type__in=["Create", "Update"]
    )
    qs.update(deleted_at=timezone.now(), visibility="deleted")

    delete_payload = {
        "@context": ["https://www.w3.org/ns/activitystreams"],
        "id": absolute_url(reverse("activity", args=[uuid4()])),
        "type": "Delete",
        "actor": actor.actor_id,
        "object": note_id,
        "to": [PUBLIC],
        "cc": [actor.followers_url],
    }

    delete_act = FediActivity.objects.create(
        actor=actor,
        ap_id=delete_payload["id"],
        type="Delete",
        payload=delete_payload,
        visibility="public",
    )
    enqueue_fanout(delete_act)
