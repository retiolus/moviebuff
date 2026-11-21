"""The title an event names, and the entry it leaves on a member's shelves.

The half of an incoming event that is about this catalogue rather than about the
server that sent it. :mod:`connections.ingest` settles whether an event is one
this connection may speak for and what its member asked to have recorded; what
is left — which film or episode this is, and what writing it down costs — is
settled here, and the two halves share nothing but the three words below.

Finding the title is allowed to be slow and is never allowed to guess. This runs
on a worker, so a film nobody here has opened a page for yet is fetched from
TMDB rather than refused; a title matched by its name, on the other hand, would
file somebody's evening under a film they have never seen, so an event whose
numbers name nothing here comes back unplaced, with a sentence saying so.

Writing it down goes through the doors a member's own tap goes through —
:func:`tv.services.viewings.quick_watch`, the fill-only path an import uses — so that an
evening arriving from a media server is published as an evening rather than as
twelve viewings in a row. Every viewing carries the reference the far side names it
by, one item on one day, and it is that reference, enforced by a constraint,
which makes a hook replayed before midnight land on the row it already wrote.
"""

from __future__ import annotations

from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from connectors.plugin_payload import (
    EPISODE_ITEM,
    SEASON_ITEM,
    SERIES_ITEM,
)
from moviebuff.viewing_dates import Precision, is_news
from moviebuff.visibility import default_for
from movies.entries import remove_viewing as remove_film_viewing
from movies.entries import unlog_movie
from movies.models import PROVIDER_IMDB as FILM_IMDB
from movies.models import PROVIDER_TMDB as FILM_TMDB
from movies.models import Movie, Watched
from movies.publishing import publish_viewing, said
from movies.selectors import logged_entry, resolve_movie
from movies.services import catalogue_movie
from tv.models import PROVIDER_IMDB as SHOW_IMDB
from tv.models import PROVIDER_TMDB as SHOW_TMDB
from tv.models import PROVIDER_TVDB as SHOW_TVDB
from tv.models import TvEpisode, TvShow, TvWatch, subject_field
from tv.numbering import episode_at
from tv.selectors import logged_watch, resolve_subject
from tv.services.catalogue import ensure_show
from tv.services.progress import clear_progress, recompute_progress
from tv.services.removals import clear_ticks_from, remove_viewing
from tv.services.viewings import quick_watch, set_watched

from .models import InboxEvent

# What an event turned out to mean here, which is a shorter list than the verbs a
# media server has: it was watched, it was taken back, or it was graded. Read in
# :mod:`connections.ingest`, acted on below.
WATCH = "watch"
TAKE_BACK = "take back"
GRADE = "grade"


# --- Finding the title in this catalogue -------------------------------------


def subject_of(watch):
    """Return what this catalogue calls the thing that was watched, and why it could not.

    Reaching TMDB for a title nobody here holds is legitimate: this runs on a
    worker, never inside a request. What it must not do is guess. A title matched
    by its name would file somebody's evening under a film they have never seen,
    and a row saying plainly that nothing here answers to it is worth more to them
    than a wrong one nobody notices.
    """
    if watch.is_movie:
        return _film(watch.ids), str(_("Nothing in this catalogue answers to that movie."))
    if watch.item_kind == EPISODE_ITEM:
        return _episode(watch), str(_("Nothing in this catalogue answers to that episode."))
    if watch.item_kind == SERIES_ITEM:
        return _series(watch.ids), str(_("Nothing in this catalogue answers to that series."))
    if watch.item_kind == SEASON_ITEM:
        # A season travels with its own numbers and without its series', since the
        # payload only carries a series beside an episode. Its numbers are in a
        # catalogue's season space rather than its show space, so reading one as
        # the other would file this under whichever unrelated series happened to
        # share the figure. Nothing is lost by refusing: marking a season on a
        # media server marks its episodes too, and those arrive as events of their
        # own, each of which says which series it belongs to.
        return None, str(_("A season on its own does not say which series it belongs to."))
    return None, str(_("This server has no shelf for that kind of item."))


def _film(ids):
    """Return the film these numbers name, cataloguing it from TMDB if it is new."""
    tmdb_id = _number(ids.get("tmdb"))
    movie = resolve_movie(FILM_TMDB, tmdb_id) or resolve_movie(FILM_IMDB, ids.get("imdb"))
    if movie is not None:
        return movie
    # Fetched rather than refused: a member's own library is full of films nobody
    # on this server has opened a page for yet. Only the TMDB number can do it —
    # an IMDb id finds what is already here and catalogues nothing.
    return catalogue_movie(tmdb_id) if tmdb_id else None


def _series(ids):
    """Return the show these numbers name, ingesting it from TMDB if it is new."""
    tmdb_id = _number(ids.get("tmdb"))
    for provider, value in (
        (SHOW_TMDB, tmdb_id),
        (SHOW_TVDB, ids.get("tvdb")),
        (SHOW_IMDB, ids.get("imdb")),
    ):
        subject = resolve_subject(provider, value)
        # Taken only when it is a show. The secondary table holds seasons and
        # episodes under providers of their own, and a number landing on one of
        # those is not the series this event was about.
        if isinstance(subject, TvShow):
            return subject
    return ensure_show(tmdb_id) if tmdb_id else None


def _episode(watch):
    """Return the canonical episode an event names, opening its season if need be.

    Reached through the series and the two numbers rather than through the
    episode's own ids, and that is not a shortcut passed over. A media server
    numbers an episode in whichever catalogue happened to scan it, in an id space
    of its own; the same figure read as a series id would land on an unrelated
    show. The series is the one identity both sides agree on, and the numbers
    beside it are what this catalogue already resolves an episode by, in whichever
    of the two numberings they turn out to be — see :mod:`tv.numbering`.
    """
    show = _series(watch.series_ids)
    if show is None or watch.season_number is None or watch.episode_number is None:
        return None
    return episode_at(
        show=show, season_number=watch.season_number, episode_number=watch.episode_number
    )


def _number(value) -> int | None:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


# --- Writing it down ---------------------------------------------------------


def act(user, action, subject, watch, stamped, *, source):
    """Do what the event said, and return the status and the sentence for the row."""
    if action == TAKE_BACK:
        return _take_back(user, subject, watch, source)
    if action == GRADE:
        return _grade(user, subject, watch)
    return _log(user, subject, watch, stamped, source)


def _reference(watch, stamped) -> str:
    """Name this viewing the way the far side names it: one item, on one day.

    The trade-off is the whole of the choice. The item's id alone would say "this
    film, ever", so a member watching something again next month would find the
    second viewing silently refused for good. The full timestamp would say "this
    file, at this instant", so a hook replayed — and every media server replays
    one it thinks failed — would double the evening. A day is where the two stop
    hurting: the same event arriving three times before midnight is one viewing,
    and a genuine rewatch in October gets a row of its own.

    Which day, when the event carries no moment of its own, is the day it
    arrived — never the day a worker got round to it. A mark made on something
    never played carries no time at all, and dating one by the clock at the
    moment it is read would let a queue that drained across midnight write two
    viewings for one evening, and write different ones each time it was read.
    """
    day = timezone.localdate(watch.played_at or stamped)
    return f"{watch.item_id}:{day.isoformat()}"[:255]


def _log(user, subject, watch, stamped, source):
    if isinstance(subject, Movie):
        return log_film(user, subject, watch, stamped, source=source)
    return _log_subject(user, subject, watch, stamped, source)


def log_film(user, movie, watch, stamped, *, source, visibility=None):
    """Write the viewing, and let the constraint answer for an event seen before."""
    reference = _reference(watch, stamped)
    try:
        with transaction.atomic():
            entry = Watched.objects.create(
                user=user,
                movie=movie,
                watched_date=watch.played_at or stamped,
                rating=watch.rating,
                source=source,
                source_ref=reference,
                visibility=visibility or default_for(user),
            )
            publish_viewing(entry, sent=is_news(entry.watched_date, Precision.DAY))
    except IntegrityError:
        # The database has answered: something of ours already carries this name.
        # Asked of the rows instead, the question would have the wrong answer — a
        # viewing taken back is kept rather than destroyed and is hidden from the
        # default reader, so a replay would quietly write it a second time and
        # undo the member's retraction on their behalf.
        return InboxEvent.IGNORED, _refused(
            Watched.all_viewings.filter(user=user, source=source, source_ref=reference)
        )
    return InboxEvent.PROCESSED, _("Logged as watched.")


def _log_subject(user, subject, watch, stamped, source):
    """Log a series subject through the same door a member's own tap goes through."""
    if logged_watch(subject, user) is not None:
        return InboxEvent.IGNORED, _("This was already logged on your account.")
    reference = _reference(watch, stamped)
    try:
        with transaction.atomic():
            # Through quick_watch rather than around it. It is what opens and
            # settles the run a tick belongs to, and the run is the reason twelve
            # episodes watched back to back publish one note instead of twelve —
            # which is the difference between a member's followers seeing an
            # evening and seeing a flood.
            quick_watch(
                user,
                subject,
                source=source,
                source_ref=reference,
                # Dated now until a media server's own time is read; sent by the
                # day it was played, as a viewing logged here is.
                sent=is_news(watch.played_at or stamped, Precision.DAY),
            )
    except IntegrityError:
        return InboxEvent.IGNORED, _refused(
            TvWatch.all_viewings.filter(user=user, source=source, source_ref=reference)
        )
    return InboxEvent.PROCESSED, _("Logged as watched.")


def _refused(rows) -> str:
    """Say which of the two things a refused write meant, since they read alike.

    The constraint fires on a viewing that is already standing and on one the
    member has since taken back, and telling somebody the second was already
    recorded is the one sentence here that is false: their shelf does not hold
    it, and reading the row again will not put it there. So the two are told
    apart and each is said.

    What is not done is putting it back. Nothing in a payload distinguishes a
    delivery a media server repeated from a mark somebody made a second time on
    purpose, and between undoing a member's retraction on a guess and leaving
    them to mark it here themselves, only one of those is recoverable.
    """
    if rows.filter(removed_at__isnull=False).exists():
        return str(_("You took that viewing back here, so it was left where you put it."))
    return str(_("This viewing was already recorded from your media server."))


def _take_back(user, subject, watch, source):
    """Undo what this connection wrote, and nothing else.

    An unmark on a media server is about a file on somebody's disk. It is not them
    taking back an evening they logged here by hand, and it never reaches one: the
    only rows it can touch are those carrying this connection's own reference to
    that item, whatever day it was written on.

    What goes is the viewing, the note the peers were told about, and the ticks that
    viewing swept in below it — those last found by the name this connection wrote
    them under, since a viewing somebody sat and ticked off here carries another.
    The standing goes with them when nothing of the member's own is left holding
    it up; where they have viewings of their own beside ours, the standing is
    theirs and only the count underneath is taken again.
    """
    prefix = f"{watch.item_id}:"
    if isinstance(subject, Movie):
        return _take_back_film(user, subject, prefix, source)
    return _take_back_subject(user, subject, prefix, source)


def _take_back_film(user, movie, prefix, source):
    ours = Watched.objects.filter(
        user=user, movie=movie, source=source, source_ref__startswith=prefix
    )
    if not ours.exists():
        return InboxEvent.IGNORED, _("Nothing this connection logged for that movie is on record.")
    if Watched.objects.filter(user=user, movie=movie).exclude(pk__in=ours.values("pk")).exists():
        for entry in ours:
            remove_film_viewing(entry)
    else:
        unlog_movie(user, movie)
    return InboxEvent.PROCESSED, _("Taken back off your watched movies.")


def _take_back_subject(user, subject, prefix, source):
    watches = TvWatch.objects.filter(user=user, **{subject_field(subject): subject})
    ours = watches.filter(source=source, source_ref__startswith=prefix)
    if not ours.exists():
        return InboxEvent.IGNORED, _("Nothing this connection logged for that is on record.")
    # All four writes or none. What decides whether there is anything to do here
    # is whether our own viewings are still standing, and the first of these takes
    # that away: a run that stopped after it would be read again, find nothing of
    # ours left, and answer that this connection had written nothing — leaving the
    # episodes it swept in ticked off for good under a standing nobody holds.
    with transaction.atomic():
        for entry in ours:
            remove_viewing(entry)
        # The episodes a viewing of ours swept in go with it, and only those. They
        # carry this connection's name and no reference of their own — one
        # reference names one item on the far side, and the constraint that makes
        # a replay land on the row it already wrote would not let a season's worth
        # of episodes share it — so the name is what they are found by, and what
        # somebody ticked here by hand has another name and stays.
        clear_ticks_from(user, subject, source)
        if not isinstance(subject, TvEpisode) and not watches.exists():
            # Nothing of the member's is left standing on it, so the standing they
            # were put at by this connection goes too. With a viewing of their own
            # still there, it is theirs and is left alone — and an episode holds no
            # standing of its own in the first place, only the count above it.
            clear_progress(user, subject)
        # Where the member stands is counted from the viewings underneath, so it
        # has to be counted again the moment one of them stops counting.
        recompute_progress(user, subject)
    return InboxEvent.PROCESSED, _("Taken back off your watched list.")


def _grade(user, subject, watch):
    """Fill a grade in, and never replace one.

    The rule an import already promises, held to here for the same reason: what
    somebody typed on this server outranks what another one says about them. A
    media server is not even a person — a grade can arrive from whoever had the
    remote — so a title already graded here keeps the grade it has, and the row
    says so rather than saying nothing.

    A grade is also not a viewing. Nothing is logged from one: a member with
    nothing here to put it on is told that, instead of having an evening invented
    for them out of a star rating.
    """
    if isinstance(subject, Movie):
        return _grade_film(user, subject, watch)
    return _grade_subject(user, subject, watch)


def _grade_film(user, movie, watch):
    entry = logged_entry(movie, user)
    if entry is None:
        return InboxEvent.IGNORED, _("There is nothing logged here to put that rating on.")
    if entry.rating is not None:
        return InboxEvent.IGNORED, _("You had already graded that here, so your grade stands.")
    before = said(entry)
    entry.rating = watch.rating
    with transaction.atomic():
        entry.save(update_fields=["rating"])
        if said(entry) != before:
            publish_viewing(entry, sent=is_news(entry.watched_date, entry.watched_precision))
    return InboxEvent.PROCESSED, _("Added the rating you had not recorded.")


def _grade_subject(user, subject, watch):
    entry = logged_watch(subject, user)
    if entry is None:
        return InboxEvent.IGNORED, _("There is nothing logged here to put that rating on.")
    if entry.rating is not None:
        return InboxEvent.IGNORED, _("You had already graded that here, so your grade stands.")
    # Through the fill-only path an import uses, which is where this promise is
    # already written down, and which knows to take a graded episode out of the
    # run it was ticked in so that it can answer for itself.
    set_watched(user, subject, rating=watch.rating, fill_only=True)
    return InboxEvent.PROCESSED, _("Added the rating you had not recorded.")
