from django.utils.functional import SimpleLazyObject

from users.middleware import profile_columns

from .access import can
from .models import Capability
from .sections import may_enter
from .selectors import active_rules, announcements_for
from .selectors_members import standing_notice


def moderation(request):
    """Give every page what it may draw of the moderation area, each read only if asked.

    ``MODERATION``: whether the reader has a page to open there; holding a
    capability whose page does not exist yet is not a way in. ``MODERATES``:
    whether the reader may open an account's moderation page, for a member of
    this server (``members``) and for an account elsewhere (``accounts``) — what
    an account's page offers them. ``ANNOUNCEMENTS``:
    the running ones the reader has not closed. ``SERVER_RULES``: the rules, for
    the sign-up form. ``STANDING``: what a signed-in member is to be told of a
    restriction on their account or a decision they have not read, or ``None``.
    """
    return {
        "MODERATION": SimpleLazyObject(lambda: may_enter(request.user)),
        "MODERATES": SimpleLazyObject(
            lambda: {
                "members": can(request.user, Capability.MANAGE_USERS),
                "accounts": can(request.user, Capability.MANAGE_FEDERATION),
            }
        ),
        "ANNOUNCEMENTS": SimpleLazyObject(lambda: announcements_for(request)),
        "SERVER_RULES": SimpleLazyObject(lambda: list(active_rules())),
        "STANDING": SimpleLazyObject(
            lambda: (
                standing_notice(request.user, profile_columns(request))
                if request.user.is_authenticated
                else None
            )
        ),
    }
