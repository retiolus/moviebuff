"""A profile changed, and the servers holding a copy of it have to be told.

ActivityPub §6.3 says an ``Update`` carries the object as it now stands and
replaces what its receiver held. A profile is such an object: every server that
has heard of an account keeps its name, its words and its picture, and until
this existed none of them ever learned that any of the three had moved.
"""

from __future__ import annotations

from fedi.actors.document import actor_document
from fedi.models import FediFollower
from fedi.utils import ap_actor, enqueue_fanout, save_activity
from moviebuff.logs import log_evt

# The parts of a profile another server keeps its own copy of. Changing one of
# them is what an Update is for; changing anything else — a language, whether
# specials count towards a show — never left this server, and announcing it
# would be telling followers about something they cannot see.
FEDERATED_FIELDS = frozenset(
    {
        "display_name",
        "summary",
        "website",
        "avatar_url",
        "fedi_enabled",
        "fedi_discoverable",
    }
)


def publish_profile_update(user, *, profile=None) -> int:
    """Send the account's current document to its followers. Returns deliveries.

    The whole document goes, not the part that moved: an ``Update`` replaces
    the object it names, and a peer sent half a profile would show half a
    profile.
    """
    from users.models import get_or_create_profile

    profile = profile if profile is not None else get_or_create_profile(user)
    actor = getattr(user, "fediactor", None)
    if actor is None or not profile.fedi_enabled:
        # Nothing this account does leaves the server while that switch is off,
        # and saying the profile changed is something it does.
        return 0
    if not actor.followers.filter(state=FediFollower.ACCEPTED).exists():
        # An Update is how a profile is pushed, not how it is recorded. The
        # document it carries is what the actor address already answers with,
        # so one written with nobody to deliver it to tells no reader anything
        # they could not have fetched, and every profile saved on a quiet
        # account would leave a copy of itself in the outbox.
        return 0

    document = actor_document(user, profile=profile, actor=actor)
    # The activity carries the context. An embedded object repeating it states
    # the same terms twice, and the outer one is what a reader expands against.
    context = document.pop("@context")
    activity = save_activity(
        actor,
        "Update",
        {"@context": context, "actor": ap_actor(actor), "object": document},
        visibility="public",
    )
    delivered = enqueue_fanout(activity)
    log_evt(
        "profile.update.published",
        actor_id=actor.actor_id,
        ap_id=activity.ap_id,
        deliveries=delivered,
    )
    return delivered
