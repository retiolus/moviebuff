"""Why a member's media server could not be used, said in their language.

The connectors raise a ``Refusal``, never a sentence: nothing under ``connectors/`` imports Django.
"""

from __future__ import annotations

from django.utils.translation import gettext_lazy as _

from connectors.media_server import Refusal, UnreachableServer

_SAID = {
    Refusal.NOT_AN_ADDRESS: _("That is not a web address. Check it."),
    Refusal.NOT_HTTPS: _("The address has to start with https://."),
    Refusal.NO_HOST: _("That address names no server. Check it."),
    Refusal.UNKNOWN_NAME: _("No server answers to %(host)s. Check the address for a typo."),
    Refusal.LOOKUP_TOO_SLOW: _("Looking up %(host)s took too long. Try again in a moment."),
    Refusal.PRIVATE_ADDRESS: _(
        "%(host)s is on a private network. Give an address reachable from the internet."
    ),
    Refusal.NO_ANSWER: _(
        "Nothing answered at %(host)s. Check that your server is on and reachable "
        "from the internet."
    ),
    Refusal.KEY_REFUSED: _("Your server refused access. Check your key, or ask for a new code."),
    Refusal.REDIRECTED: _("Your server redirects that address. Give the address it leads to."),
    Refusal.NOT_FOUND: _(
        "No media server answers at that address. Check it, including any path after the name."
    ),
    Refusal.ERROR_STATUS: _("Your server answered with error %(status)s. Try again later."),
    Refusal.TOO_LARGE: _(
        "Your server sent too much at once. Bring your library across with a file instead."
    ),
    Refusal.TOO_SLOW: _(
        "Your server took too long to answer. Try again later, or bring your library "
        "across with a file."
    ),
    Refusal.UNREADABLE: _(
        "That address sent an answer that cannot be read. Check that it is your server's."
    ),
    Refusal.NOT_JELLYFIN: _("That address does not answer like Jellyfin. Check it."),
    Refusal.QUICK_CONNECT_OFF: _(
        "Quick Connect is off on your Jellyfin. Its administrator turns it on under "
        "Dashboard, then General."
    ),
    Refusal.TOO_OLD: _("Your Jellyfin is too old for a code. Use a key instead."),
    Refusal.CODE_NOT_HONOURED: _("Your server did not accept that code. Ask for a new one."),
    Refusal.NO_ACCOUNT: _(
        "Your server did not say whose key that is. Fill in the account whose library to read."
    ),
    Refusal.UNSUPPORTED_KIND: _("MovieBuff cannot get a library from that kind of server."),
    Refusal.PLEX_AWAY: _("Plex could not be reached. Try again in a moment."),
    Refusal.PLEX_REFUSED: _("Plex refused the request with error %(status)s. Try again later."),
    Refusal.PLEX_UNREADABLE: _("Plex answered something that cannot be read. Try again later."),
    Refusal.SIGN_IN_OVER: _("That sign-in to Plex is over. Sign in again."),
    Refusal.NO_REMOTE_ACCESS: _(
        "Your Plex server gives no address MovieBuff can reach. Turn Remote Access on "
        "in its settings, or import a Tautulli history."
    ),
    Refusal.NOT_SHARED: _(
        "Your Plex server refused your account. Check that it is still shared with you."
    ),
    Refusal.SERVER_GONE: _("Your Plex account no longer lists that server."),
    Refusal.LIBRARY_TOO_LARGE: _("The library holds more than can be read at once."),
    Refusal.HISTORY_TOO_LARGE: _("The history holds more than can be read at once."),
    Refusal.NOTHING_CHOSEN: _("Nothing was chosen to read."),
    Refusal.NO_PLEX_PASS: _("Plex sends webhooks only with Plex Pass, so nothing changed."),
}


def said(refusal: UnreachableServer) -> str:
    """Return why a member's server could not be used, in the active language."""
    return str(_SAID[refusal.reason]) % {"host": refusal.host, "status": refusal.status}
