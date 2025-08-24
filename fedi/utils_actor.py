from django.urls import reverse
from .utils import absolute_url


def canonicalize_local_actor(actor, save=False):
    username = actor.user.username
    actor.actor_id = absolute_url(reverse("actor", args=[username]))
    actor.inbox_url = absolute_url(reverse("inbox", args=[username]))
    actor.outbox_url = absolute_url(reverse("outbox", args=[username]))
    actor.followers_url = absolute_url(reverse("followers", args=[username]))
    actor.following_url = absolute_url(reverse("following", args=[username]))
    if save:
        actor.save(
            update_fields=[
                "actor_id",
                "inbox_url",
                "outbox_url",
                "followers_url",
                "following_url",
            ]
        )
    return actor
