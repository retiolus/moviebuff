"""Where a member reads their own media server, and how to open a title on it.

Every other address in this app is somewhere this server dials. This one is
somewhere a *browser* goes, and that single difference decides everything here.
A living-room media server is reached over plain http, at a name no public
resolver knows, on a network this VPS cannot route to — which is precisely what
:func:`connectors.jellyfin_connector.safe_base_url` exists to refuse, and rightly
so, since what travels on that road is a member's own access token. Nothing
travels on this one. So the guard here is not that guard with its edges filed
off: it is a different question with one answer, and :func:`safe_browse_url` asks
only that.

What it asks is whether the string can be put in an ``href`` at all. A scheme is
not decoration in that position — ``javascript:`` in a link a member's own page
draws is script running as them — so two schemes are allowed and everything else
is refused whole, credentials in the address with them.

The link itself carries no identifier belonging to the member's server, and there
is none to carry: the plugin sends no id of its own, deliberately, because an id
that means something inside one media server means nothing in a catalogue (see
:mod:`connectors.plugin_payload`). What it carries instead is what this catalogue
already knows — the numbers a film or a show is filed under, and which episode of
it — and the resolving happens on the far side, inside the member's own signed-in
session, at the moment they click. That is why a button can be offered for a
title nobody here knows is on their server: this server never claims it is there,
it asks, and their own server answers honestly.

Which means the whole exchange needs their plugin. A connection made with an API
key has no script on the other end to hear the question, so it has no address
kept here either, and the button is simply not drawn. The presence of an address
is the whole of that test.
"""

from __future__ import annotations

from urllib.parse import urlencode, urlsplit, urlunsplit

from .selectors import browsable_for

# What a browser may be sent to. Not a preference and not a security posture
# borrowed from the fetching road: it is the list of schemes that navigate, as
# against the ones that execute.
BROWSE_SCHEMES = ("http", "https")

# Longer than any address anybody types and shorter than the column. The cap is
# here because the string arrives from outside — a plugin spends a code and says
# where it was spent from — and nothing that arrives from outside decides how
# much of a row it takes.
MAX_URL = 200

# Where the far side is reached. The web client rather than an endpoint of the
# plugin's own, because a plugin endpoint would have to answer a bare browser
# navigation, which carries no token — so it would have to be anonymous, and an
# anonymous endpoint that says whether a film is in somebody's library is a
# library index for anyone who can reach the machine. Inside the web client the
# member is already signed in, and the question is asked as them.
OPEN_PATH = "/web/index.html"

# What the script on the other side reads to know this is not an ordinary visit.
OPEN_PARAM = "moviebuff_open"

MOVIE = "movie"
SHOW = "show"
SEASON = "season"
EPISODE = "episode"


def safe_browse_url(said: str) -> str:
    """Return the address as it can be linked to, or ``""`` if it cannot be.

    Normalising and judging are one pass because they answer the same question:
    what comes back is what will be written into an ``href``, so anything this
    does not understand well enough to rebuild is something it refuses rather
    than passes through. A query string and a fragment are dropped for that
    reason — this address is a base that :func:`open_link` appends to, and one
    arriving with a hash on it would put the parameters somewhere the far side
    never looks.
    """
    said = (said or "").strip()
    if not said or len(said) > MAX_URL:
        return ""
    parts = urlsplit(said)
    if parts.scheme not in BROWSE_SCHEMES or not parts.hostname:
        return ""
    # An address carrying a name and a password is one somebody was handed rather
    # than one they use, and it is not something to keep in a row or draw into a
    # page. Refused whole instead of stripped, because quietly changing what a
    # member gave is worse than telling them it was not taken.
    if parts.username or parts.password:
        return ""
    return urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip("/"), "", ""))


def open_link(browse_url: str, kind: str, *, title="", ids=None, season=None, episode=None):
    """Return the link that opens one title on a member's own server, or ``None``.

    ``None`` where there is nothing to ask with. A title this catalogue holds no
    external number for cannot be looked for on the other side at all, and a
    button that could only ever fail is worse than no button: it teaches a member
    that the feature does not work.

    A season and an episode are asked for by their show's numbers and their own
    place under it, never by numbers of their own. TMDB gives a season no
    identifier that can be dereferenced, media servers file episodes under
    whichever provider the library was built from, and both sides already agree
    on what season two, episode five means.
    """
    base = safe_browse_url(browse_url)
    numbers = {name: value for name, value in (ids or {}).items() if value}
    if not base or kind not in (MOVIE, SHOW, SEASON, EPISODE) or not numbers:
        return None
    asked = {OPEN_PARAM: kind, **{name: str(value) for name, value in numbers.items()}}
    if season is not None:
        asked["season"] = str(season)
    if episode is not None:
        asked["episode"] = str(episode)
    # Sent along so the far side can name what it could not find. "Nothing here
    # under that number" is a sentence about us; "The Matrix is not in this
    # library" is a sentence about a member's evening.
    if title:
        asked["title"] = title
    return {
        "source": "jellyfin",
        # The brand, never translated: a member matches it against the software
        # they are running, the same rule the register next door keeps.
        "name": "Jellyfin",
        "url": f"{base}{OPEN_PATH}?{urlencode(asked)}",
    }


def open_at(viewer, kind, *, title="", ids=None, season=None, episode=None):
    """Return the viewer's own link to this title, or ``None`` for everybody else.

    The reader is the whole of the question. A link to a machine in somebody's
    living room means nothing to anyone but them, and saying out loud on a public
    page that this member runs a media server at that address would be a fact
    about their household published on the strength of a film they logged. So it
    is built from the reader's own connection, never from the page's owner, and
    a page read by anybody else is the page as it always was.
    """
    connection = browsable_for(viewer)
    if connection is None:
        return None
    return open_link(
        connection.browse_url, kind, title=title, ids=ids, season=season, episode=episode
    )
