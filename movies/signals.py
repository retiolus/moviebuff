from django.conf import settings
from django.db.models.signals import post_save, pre_save
from django.dispatch import receiver
from django.utils.html import escape
from django.urls import reverse
import uuid

from .models import Watchlist, Watched
from fedi.models import FediActivity
from fedi.utils import absolute_url, enqueue_fanout, should_publish_event

PUBLIC = "https://www.w3.org/ns/activitystreams#Public"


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
    activity_uuid = uuid.uuid4()
    note_uuid = uuid.uuid4()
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
        note["attachment"] = [{"type": "Image", "url": attachment_url}]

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
    url = absolute_url(f"/movies/details/{movie.id}")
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
    url = absolute_url(f"/movies/details/{movie.id}")
    title = escape(movie.title)
    if created:
        date_str = instance.watched_date.date().isoformat()
        content = f"watched <a href=\"{url}\">{title}</a> on {date_str}"
        _create_note(
            instance.user,
            content,
            attachment_url=movie.poster_url_card,
            kind="WATCHED_MARK",
            movie=movie,
        )
        return

    # rating updated
    if instance.rating is not None and instance.rating != getattr(instance, "_prev_rating", None):
        content = f"rated <a href=\"{url}\">{title}</a> ⭐ {instance.rating}/5"
        _create_note(
            instance.user,
            content,
            attachment_url=movie.poster_url_card,
            kind="RATING_UPDATE",
            movie=movie,
        )
    # review created
    if instance.review and instance.review != getattr(instance, "_prev_review", ""):
        safe_review = escape(instance.review)
        content = f"{safe_review} <a href=\"{url}\">Read on MovieBuff</a>"
        _create_note(
            instance.user,
            content,
            attachment_url=movie.poster_url_card,
            kind="REVIEW_UPDATE",
            movie=movie,
        )
