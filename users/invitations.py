"""The token a sign-up link carries to say which member shares it, and who that is.

Signed with the server's secret, so nobody can write a link in somebody else's name.
The link opens nothing: approval and address confirmation apply as without it.
"""

from django.contrib.auth import get_user_model
from django.core import signing

SALT = "users.invitations.via"
# As long as a signed username can be: what is read from an address is cut before it is checked.
TOKEN_MAX = 256
# The link a visitor came by, kept for the pages they read before signing up.
SESSION_KEY = "sign_up_via"


def via_token(member) -> str:
    """Return the token that names ``member`` on a sign-up link."""
    return signing.Signer(salt=SALT).sign(member.get_username())


def username_in(token: str) -> str:
    """Return the username ``token`` was signed for, or ``""`` for anything else."""
    try:
        return signing.Signer(salt=SALT).unsign((token or "")[:TOKEN_MAX])
    except signing.BadSignature:
        return ""


def remember_via(request) -> None:
    """Keep the token of the link ``request`` came by, if the server signed it, until a sign-up."""
    token = (request.GET.get("via") or "")[:TOKEN_MAX]
    if username_in(token):
        request.session[SESSION_KEY] = token


def via_in(request) -> str:
    """The token of the link a sign-up came by: in its address, else the one kept."""
    return request.POST.get("via") or request.GET.get("via") or request.session.get(SESSION_KEY, "")


def forget_via(request) -> None:
    """Drop the kept token once the sign-up it was kept for is sent."""
    request.session.pop(SESSION_KEY, None)


def _in_good_standing():
    # A member held back by the moderators, or leaving, is never named on a stranger's page.
    return (
        get_user_model()
        .objects.filter(is_active=True, userprofile__restriction="", fediactor__isnull=False)
        .select_related("userprofile", "fediactor")
    )


def inviter_in(token: str):
    """Return the member a sign-up link's token names, or ``None`` when it should be ignored."""
    username = username_in(token)
    return _in_good_standing().filter(username=username).first() if username else None


def inviter_of(member):
    """Return whoever invited ``member``, while they are still one to be shown."""
    profile = getattr(member, "userprofile", None)
    if profile is None or profile.invited_by_id is None:
        return None
    return _in_good_standing().filter(pk=profile.invited_by_id).first()
