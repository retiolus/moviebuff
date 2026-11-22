from django.utils.functional import SimpleLazyObject

from users.middleware import profile_columns

from .access import can
from .models import Capability
from .sections import may_enter
from .selectors import announcements_for
from .selectors_members import standing_notice
from .services.alerts import alert_switches_for


def moderation(request):
    """Give every page what it may draw of the moderation area, each read lazily."""
    return {
        "MODERATION": SimpleLazyObject(lambda: may_enter(request.user)),
        "MODERATES": SimpleLazyObject(
            lambda: {
                "members": can(request.user, Capability.MANAGE_USERS),
                "accounts": can(request.user, Capability.MANAGE_FEDERATION),
            }
        ),
        "ALERTS": SimpleLazyObject(lambda: alert_switches_for(request.user)),
        "ANNOUNCEMENTS": SimpleLazyObject(lambda: announcements_for(request)),
        "STANDING": SimpleLazyObject(
            lambda: (
                standing_notice(request.user, profile_columns(request))
                if request.user.is_authenticated
                else None
            )
        ),
    }
