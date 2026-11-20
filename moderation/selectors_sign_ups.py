"""Reading who asked to join, the invitations out, and the blocked e-mail providers."""

from django.contrib.auth import get_user_model
from django.db.models.functions import Lower

from users.models import EmailDomainBlock, Invite, SignUpRequest
from users.selectors_sign_ups import covering_domains, live_sign_ups, waiting_for_moderators

from .access import can
from .models import Capability

SIGN_UP_STATES = ("waiting", "unconfirmed", "refused")


def sign_up_queue(state: str = "waiting", *, newest_first: bool | None = None):
    """The requests to answer or still waiting for their address, oldest first; or those
    turned down, latest first. ``newest_first`` turns either around."""
    if state == "refused":
        requests, when = live_sign_ups().filter(refused_at__isnull=False), "refused_at"
    elif state == "unconfirmed":
        requests, when = live_sign_ups().exclude(confirm_token_hash=""), "created_at"
    else:
        requests, when = waiting_for_moderators(), "created_at"
    if newest_first is None:
        newest_first = state == "refused"
    order = (f"-{when}", "-pk") if newest_first else (when, "pk")
    return requests.order_by(*order).select_related("invite")


def with_warnings(requests: list[SignUpRequest]) -> list[SignUpRequest]:
    """Mark on each request what a moderator should know before answering it.

    ``blocked_by``: the blocked provider its address is from, blocked since it
    asked. ``address_in_use``: a member already signs in with that address.
    Two queries for the whole page.
    """
    addresses = {request.email.lower() for request in requests}
    in_use = set(
        get_user_model()
        .objects.annotate(spelled=Lower("email"))
        .filter(spelled__in=addresses)
        .values_list("spelled", flat=True)
    )
    domains = {domain for request in requests for domain in covering_domains(request.email)}
    blocked = set(
        EmailDomainBlock.objects.filter(domain__in=domains).values_list("domain", flat=True)
    )
    for request in requests:
        request.address_in_use = request.email.lower() in in_use
        request.blocked_by = next(
            (domain for domain in covering_domains(request.email) if domain in blocked), ""
        )
    return requests


def awaiting_address_count() -> int:
    """How many requests wait for their applicant to confirm an address: not yet the moderators'."""
    return live_sign_ups().exclude(confirm_token_hash="").count()


def invites_for(user):
    """The invitations ``user`` may see: all for whoever answers sign-ups, else their own."""
    invites = Invite.objects.select_related("created_by")
    if can(user, Capability.MANAGE_SIGN_UPS):
        return invites
    return invites.filter(created_by=user)
