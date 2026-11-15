"""The token a sign-up link carries to say which member shares it.

Signed with the server's secret, so that nobody can write a link in somebody
else's name: only the server hands out a member's token, on pages of theirs.
The name stays readable inside it, which keeps a link short and needs nothing
stored.
"""

from django.core import signing

SALT = "users.invitations.via"
# As long as a signed username can be: what is read from an address is cut
# before it is checked.
TOKEN_MAX = 256


def via_token(member) -> str:
    """Return the token that names ``member`` on a sign-up link."""
    return signing.Signer(salt=SALT).sign(member.get_username())


def username_in(token: str) -> str:
    """Return the username ``token`` was signed for, or ``""`` for anything else."""
    try:
        return signing.Signer(salt=SALT).unsign((token or "")[:TOKEN_MAX])
    except signing.BadSignature:
        return ""
