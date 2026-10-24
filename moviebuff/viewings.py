"""Where a viewing came from, for a film and for a series alike.

A different question from :mod:`moviebuff.catalogues`, which is about where a
*title* is catalogued. This is about where a *viewing* came from: the member typing
it in, a media server that scrobbled it, a list they exported from somewhere
else. The two are spelled alike and mean nothing alike, which is why they are
kept in separate modules with separate words.

One list rather than one per app, because a viewing imported from a Letterboxd
export is the same kind of fact whether it names a film or a series, and two
lists that happen to agree are how a source ends up recorded under one name in
one table and another name in the other. Each member connects their own account;
the maintainer's homelab is never a source.
"""

from django.utils.translation import gettext_lazy as _

# Logged by hand, here. The default, and the only one that carries no reference
# back to something outside this server.
SOURCE_MANUAL = "manual"
# Media servers and trackers. Jellyfin is wired — a member connects their own
# server in Settings and it posts what they watch to :mod:`connections` — and the
# rest are the names the next one would take.
SOURCE_TRAKT = "trakt"
SOURCE_PLEX = "plex"
SOURCE_JELLYFIN = "jellyfin"
SOURCE_EMBY = "emby"
SOURCE_SIMKL = "simkl"
# Read out of a file a member exported from another service and uploaded here.
SOURCE_LETTERBOXD = "letterboxd"
SOURCE_MAL = "mal"

SOURCE_CHOICES = [
    (SOURCE_MANUAL, _("Logged here")),
    (SOURCE_TRAKT, "Trakt"),
    (SOURCE_PLEX, "Plex"),
    (SOURCE_JELLYFIN, "Jellyfin"),
    (SOURCE_EMBY, "Emby"),
    (SOURCE_SIMKL, "Simkl"),
    (SOURCE_LETTERBOXD, "Letterboxd"),
    (SOURCE_MAL, "MyAnimeList"),
]

# The widest of the values above. A column narrower than this silently truncates
# a source into one that means something else.
SOURCE_MAX_LENGTH = 10
