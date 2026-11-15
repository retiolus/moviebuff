"""Tell the followers of every member without a picture of the one they now go out with.

A profile carries the MovieBuff mark as its picture when its member chose none
(:func:`fedi.actors.document.stand_in_url`). A server that copied the profile
before then holds it with no picture at all, and nothing tells it otherwise
until the member next changes something. This sends that ``Update`` now, the one
a change of picture would have sent.

Running it twice is safe by construction: a member whose last ``Update`` already
carried the mark is not sent another, and one with no follower to tell is
skipped, because an ``Update`` is how a profile is pushed, not how it is kept.
"""

import json

from django.core.management.base import BaseCommand, CommandParser
from django.db.models import Exists, OuterRef, QuerySet

from fedi.actors.document import stand_in_url
from fedi.models import FediActor, FediFollower
from fedi.services.profiles import publish_profile_update
from users.models import HIDDEN_RESTRICTIONS


class Command(BaseCommand):
    help = (
        "Send their followers the profile of every member without a picture, now that "
        "it carries the MovieBuff mark; once per member."
    )

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "--dry-run", action="store_true", help="Name who would be announced; send nothing."
        )

    def handle(self, *args, dry_run: bool = False, **opts) -> None:
        stand_in = stand_in_url()
        due = [actor for actor in _without_a_picture() if _last_picture_sent(actor) != stand_in]
        if dry_run:
            self.stdout.write(
                json.dumps({"would_announce": len(due), "accounts": [a.user.username for a in due]})
            )
            return
        deliveries = sum(publish_profile_update(actor.user) for actor in due)
        self.stdout.write(json.dumps({"announced": len(due), "deliveries": deliveries}))


def _without_a_picture() -> QuerySet[FediActor]:
    """Members who chose no picture, publish, are not hidden, and have a follower to tell."""
    told = FediFollower.objects.filter(actor=OuterRef("pk"), state=FediFollower.ACCEPTED)
    return (
        FediActor.objects.filter(
            Exists(told),
            user__userprofile__avatar_url="",
            user__userprofile__fedi_enabled=True,
        )
        .exclude(user__userprofile__restriction__in=HIDDEN_RESTRICTIONS)
        .select_related("user")
        .order_by("pk")
    )


def _last_picture_sent(actor: FediActor) -> str | None:
    """Return the picture the last ``Update`` of this account's profile carried."""
    return (
        actor.activities.filter(type="Update", payload__object__id=actor.actor_id)
        .order_by("-created_at", "-pk")
        .values_list("payload__object__icon__url", flat=True)
        .first()
    )
