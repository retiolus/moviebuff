"""What a card shows, as opposed to what a note says to the Fediverse.

A note's ``content`` is written for a reader whose server knows nothing about
movies: it names the title again, spells the grade out in stars and ends on
hashtags, because ``content`` is the only thing such a server will render.  The
same note carries the grade, the text and the day of the viewing as fields of
their own, and between MovieBuff servers those are what a card is built from.
The sentence written for the Fediverse is left to the Fediverse, and nothing on
the card is said twice.

A note with no MovieBuff structure to it — anything reaching us from a server
that does not run MovieBuff — has only its sentence, and its sentence is what it
gets.
"""

from __future__ import annotations

import calendar
import re
from datetime import UTC, datetime, time
from functools import wraps
from typing import TYPE_CHECKING
from urllib.parse import urlparse

from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime
from django.utils.safestring import mark_safe
from django.utils.translation import gettext as _

from moviebuff.viewing_dates import Precision

from .audience import shown_as
from .services.movies import (
    ACTION_FIELD,
    KNOWN_ACTIONS,
    MOVIE_TYPE,
    WATCHED,
    WATCHING,
    WATCHLIST,
    rating_of,
    release_date_of,
    review_of,
    watched_date_of,
)
from .services.pieces import content_warning, list_envelope_in, mark_in, tag_image, tags_in
from .services.tv import (
    SPELLED_OUT_SPANS,
    WIRE_COMPLETE,
    WIRE_PROGRESS,
    WIRE_STATE_DISPLAY,
    WIRE_WISHLIST,
    ensure_subject_from_note,
    episode_code,
    episodes_in,
    is_tv_note,
    level_of,
    note_subject,
    show_of,
    stands_of,
    tv_reference,
    watch_state_of,
    watched_spans_of,
)
from .utils import costing_only_the_note, normalize_ap_id, peer_moment, sanitize_remote_html
from .utils_remote import is_local_iri, localize_movie_links, peer_link, remote_profile_url

if TYPE_CHECKING:
    from .list_cards import ListPreview

# What a note that records nothing we understand is: a note, and only that.
NOTE = "note"
# A post carrying a list, which puts nothing on any shelf.
LIST = "list"

# Notes written before ``ACTION_FIELD`` say it only in the sentence they carry,
# and a note is rewritten only when its grade or its text changes — so the whole
# of what is already federated has to be read the old way.  Both patterns are
# matched against the first line alone: that is where we put them, and a review
# is free to contain the same words without meaning them.
_LEGACY_DATE = re.compile(r"\bon (\d{4}-\d{2}-\d{2})\.")
# A viewing dated to a month or a year still carries a day in ``startTime`` — the
# first of either — and says how rough it is in its sentence alone: "… in March
# 2015." or "… in 2015." See :func:`moviebuff.viewing_dates.on_the_wire`.
_ROUGH_DATE = re.compile(rf"</a> in (?:({'|'.join(calendar.month_name[1:])}) )?\d{{4}}\.")


def _first_line(content) -> str:
    return content.split("<br>", 1)[0] if isinstance(content, str) else ""


# Where a shelf standing puts a title on the page of whoever posted it. A show
# under way sits with what has been watched, the way it does on a member's own
# shelves; a title that was dropped sits on neither. One table for both kinds:
# a catalogue peer says where a film stands in the same four words.
_SHELF_ACTIONS = {
    WIRE_WISHLIST: WATCHLIST,
    # A run under way is its own shelf, here as at home: a series is only watched
    # once every announced episode has been, so filing "progress" with "complete"
    # would put almost every series still coming out among the finished ones.
    WIRE_PROGRESS: WATCHING,
    WIRE_COMPLETE: WATCHED,
}


# A film has no middle: it is seen or it is not. A catalogue peer may still say
# "progress" about one — NeoDB lets them — and that is filed the way it always
# was, with what has been watched, rather than raising a shelf a film can never
# honestly stand on.
_MOVIE_SHELF_ACTIONS = {**_SHELF_ACTIONS, WIRE_PROGRESS: WATCHED}


def tv_standing(obj: dict) -> str:
    """Return where the series a TV entry is about stands, in the wire's words.

    An episode is atomic — watched by the fact of the note existing — so its own
    ``watchState`` is always "complete" and says nothing about the series it
    belongs to. Both things that speak of a series rather than of its parts, the
    shelf an entry files it on and the badge a card puts beside its name, need the
    series' standing, and that is what a note carries in ``tv.stands``. A note
    from a server that says no such thing answers with the subject's own, which
    is all it ever had.
    """
    return stands_of(obj) or watch_state_of(obj)


def note_action(obj: dict) -> str:
    """Return what the note records: a viewing, a watchlist entry, a list, or neither.

    A TV entry says its standing outright, in a field of its own, and is read
    there rather than out of its sentence: "Want to watch Severance" contains
    neither of the words the sentence is searched for, so every show a peer
    meant to watch was filed as neither.

    What lands on a shelf is the series, so it is the series' standing that
    decides which — see :func:`tv_standing`. An evening spent on episode three
    of a run still going puts the series among the things under way, exactly as
    ticking that episode off here does.

    A list is read first: its post opens on the list's title, and "Movies I
    watched" would otherwise file a list as a viewing.
    """
    if list_envelope_in(obj):
        return LIST
    if is_tv_note(obj):
        return _SHELF_ACTIONS.get(tv_standing(obj), NOTE)
    declared = obj.get(ACTION_FIELD)
    if isinstance(declared, str) and declared.lower() in KNOWN_ACTIONS:
        return declared.lower()
    # A catalogue peer files a film on a shelf without a word of ours for it,
    # and its sentence is written in whatever language its author speaks.
    filed = _MOVIE_SHELF_ACTIONS.get(mark_in(obj).status)
    if filed:
        return filed
    opening = _first_line(obj.get("content")).lower()
    if "watchlist" in opening:
        return WATCHLIST
    if "watched" in opening:
        return WATCHED
    # A note that says nothing we understand is still a note.
    return NOTE


def note_watched_date(obj: dict):
    """Return the day the note says the movie was seen on."""
    day = watched_date_of(obj)
    if day is not None:
        return day
    match = _LEGACY_DATE.search(_first_line(obj.get("content")))
    try:
        return parse_date(match.group(1)) if match else None
    except ValueError:
        return None


def note_watched_precision(obj: dict) -> str:
    """Return how precise the day :func:`note_watched_date` read is."""
    match = _ROUGH_DATE.search(_first_line(obj.get("content")))
    if match is None:
        return Precision.DAY
    return Precision.MONTH if match.group(1) else Precision.YEAR


def note_moment(obj: dict):
    """Where a note stands in time, as something a shelf can be ordered by.

    The day it says the thing was seen, failing that the day it was posted, and
    ``None`` when it says neither. A day is not a moment, so it becomes one:
    a shelf holding entries of both kinds cannot be put in order otherwise.
    """
    day = note_watched_date(obj)
    if day is not None:
        return datetime.combine(day, time.min, tzinfo=UTC)
    return peer_moment(obj.get("published"))


def _rated_later(obj: dict, rating, watched_date, published) -> bool:
    """Whether a grade was posted on a later day than the viewing it is about.

    Both days read on the clock the note was written on: its ``startTime``
    carries the author's offset, and an evening in New York is already
    tomorrow here, a morning in Tokyo still yesterday.
    """
    if rating is None or watched_date is None or published is None:
        return False
    raw = obj.get("startTime")
    try:
        moment = parse_datetime(raw) if isinstance(raw, str) else None
    except ValueError:
        moment = None
    if moment is not None and timezone.is_aware(moment):
        return published.astimezone(moment.tzinfo).date() > moment.date()
    return timezone.localdate(published) > watched_date


def note_published(obj: dict, received=None):
    """When the note says it was written, not when this server first saw it.

    A peer's post is stored the moment it reaches us, and that can be a long
    way from when it was written: a server catching up, a follow accepted days
    later, a delivery that spent the night being retried. The row knows when we
    got it and nothing else; only the note knows when it was posted.

    Never later than it arrived, though. A note is free to claim any time it
    likes, and a claim to have been written tomorrow is one this server has
    already disproved by holding it today.
    """
    written = peer_moment(obj.get("published"))
    if written is None:
        return received
    if received is not None and written > received:
        return received
    return written


def note_rating(obj: dict):
    """The grade a note carries, whether it is about a film or about a show."""
    return rating_of(obj)


def note_review(obj: dict) -> str:
    """Return the text a note carries, as the plain text it is sent as."""
    return review_of(obj)


def note_movie(obj: dict) -> tuple[str, str]:
    """Return the name and address of the movie a note links to.

    ``movie_tag`` puts both on every note we emit, so a movie we do not hold
    locally can still be named and pointed at rather than left blank.
    """
    for tag in tags_in(obj):
        if tag.get("type") != MOVIE_TYPE:
            continue
        name = tag.get("name")
        href = tag.get("href")
        return (
            name if isinstance(name, str) else "",
            href if isinstance(href, str) else "",
        )
    return "", ""


def card_state(action: str) -> str:
    """Return what the card says the movie is to whoever posted it.

    Three states, because a series is one of three things to somebody: seen, under
    way, or on the list. A film only ever reaches two of them — it has no middle.
    A grade is not a fourth: it is a value the viewing carries, and the stars
    beside the badge already say it. A note we cannot classify claims nothing
    about the title at all.
    """
    return action if action in (WATCHED, WATCHING, WATCHLIST) else ""


# What kind of thing a card is about. A film, or one of the three levels a
# series is watched at — the same words ``level_of`` names them by, so a card
# and the catalogue call the same thing the same thing.
MOVIE = "movie"

# The few facts a card states beside the title: how long a film runs, which
# episode of which season, how many episodes a season holds. What kind of thing
# it is stays out of here — the sentence in the byline says that, and a card
# reading "watched an episode" beside a badge reading "Episode" says it twice.
#
# Always the full set of keys, never the ones a given subject happens to have:
# a caller reading a card should not have to know which shape it came in.
NO_DETAILS = {
    "runtime": None,
    "genre": "",
    "season_number": None,
    "episode_number": None,
    "episode_name": "",
    "episode_code": "",
    "episode_count": None,
    # What a sitting covered, and how much of it. Off the note, never off the
    # subject: a season is as long as it is whoever watched what of it.
    "episode_spans": [],
    "episodes_watched": None,
    # The last episode a sitting reached, as (season, episode), however many
    # stretches it ran in — ``episode_spans`` is emptied past a few of them.
    "furthest_episode": None,
}


def _movie_details(movie) -> dict:
    """Return what a card states about a film beside its title."""
    genres = movie.genres or []
    return {
        **NO_DETAILS,
        "runtime": movie.runtime_minutes,
        "genre": genres[0] if genres else "",
    }


def _names_only_the_number(name: str, number) -> bool:
    """Whether an episode's name says nothing but the number already written.

    A catalogue fills an untitled episode in rather than leaving it blank, and
    what it fills it in with is the number: "Episode 8", "Épisode 8", "E8". Read
    off the string rather than matched against a list of words, because the
    catalogue answers in whatever language it was asked in — one number, and
    at most one word beside it, is a placeholder wherever it came from.
    """
    if not name or not number:
        return False
    written = re.findall(r"\d+", name)
    if len(written) != 1 or int(written[0]) != int(number):
        return False
    return len(re.findall(r"\w+", re.sub(r"\d+", " ", name))) <= 1


def _tv_details(subject, level, show) -> dict:
    """Return what a card states about a show, a season or an episode."""
    if level == "season":
        return {
            **NO_DETAILS,
            "season_number": subject.season_number,
            # Zero is what the row holds until TMDB has said, and a season of no
            # episodes is not something to write on a card.
            "episode_count": subject.episode_count or None,
        }
    if level == "episode":
        number = subject.season.season_number
        return {
            **NO_DETAILS,
            "season_number": number,
            "episode_number": subject.episode_number,
            # Dropped when it says nothing the number beside it has not: TMDB
            # fills an untitled episode in as "Episode 8", and a chip reading
            # "S03E08 · Episode 8" says the same number twice.
            "episode_name": (
                "" if _names_only_the_number(subject.name, subject.episode_number) else subject.name
            ),
            "episode_code": episode_code(number, subject.episode_number),
        }
    genres = show.genres or []
    return {**NO_DETAILS, "genre": genres[0] if genres else ""}


# What a post has on it before anybody has counted: none of anything, and
# nothing of the reader's. A card is drawn from these when the page that built
# it did not ask — a preview, a test, an older caller — rather than from blanks
# that would print as "None".
NO_REACTIONS = {
    "likes": 0,
    "shares": 0,
    "liked": False,
    "shared": False,
    "can_act": False,
    "open_to_all": False,
    "reply_choices": (),
    "reply_default": "",
}


def note_addresses(obj: dict, local_url: str = "") -> dict:
    """Return where a post is read here and where it is read at its source.

    A post of ours is at home under its own id: that address is both, and there
    is nothing to send a reader elsewhere for. A peer's is a copy, and a copy
    has two addresses — the page this server draws it on, which is where a
    reply or a like of ours would hang from, and the original, which is where
    the whole conversation around it actually is.
    """
    # The address the card carries is the one the tables are keyed on; the
    # spelling the peer minted is kept only as somewhere to send a reader.
    minted = obj.get("id") or ""
    note_id = normalize_ap_id(minted)
    if is_local_iri(note_id):
        return {"note_id": note_id, "permalink": note_id, "origin_url": ""}
    return {
        "note_id": note_id,
        "permalink": local_url,
        "origin_url": peer_link(obj.get("url")) or peer_link(minted),
    }


def _peer_address(obj: dict, tag_href: str, note_id: str) -> str:
    """Return where a card about a title this server does not hold can lead."""
    return peer_link(tag_href) or peer_link(obj.get("url")) or peer_link(note_id)


def _attachment_url(obj: dict) -> str:
    """Return the first attachment URL an ActivityPub object carries."""
    attachments = obj.get("attachment")
    if isinstance(attachments, list) and attachments:
        first = attachments[0]
        if isinstance(first, dict):
            url = first.get("url")
            return url if isinstance(url, str) else ""
    return ""


def _peer_poster(obj: dict) -> str:
    """Return the picture a note attaches, or the cover it hangs on the work it names."""
    return peer_link(_attachment_url(obj)) or peer_link(tag_image(obj))


def _display_label(subject, level, show) -> str:
    """Return the one-line name of a TV subject in the reader's language.

    The page's twin of :func:`fedi.services.tv.tv_subject_label`, which names
    the subject on the wire and must not change with whoever reads it.
    """
    if level == "show":
        return show.display_title
    if level == "season":
        name = subject.display_name or f"Season {subject.season_number}"
        return f"{show.display_title} — {name}"
    episode_tag = episode_code(subject.season.season_number, subject.episode_number)
    label = f"{show.display_title} {episode_tag}"
    return f"{label} — {subject.display_name}" if subject.display_name else label


def _unreadable_card(
    obj,
    *,
    created=None,
    replies: int = 0,
    thread=None,
    visibility: str = "",
    author: dict | None = None,
    local_url: str = "",
    reactions: dict | None = None,
    shared_by: dict | None = None,
    answering: dict | None = None,
    **_rest,
) -> dict:
    """Return the card of a post nothing could be read off: who wrote it, and that much."""
    minted = obj.get("id") if isinstance(obj, dict) else None
    return {
        "action": NOTE,
        "state": "",
        "kind": "",
        "headline": "",
        "title": "",
        "year": None,
        "details": dict(NO_DETAILS),
        "href": "",
        "poster": "",
        "rating": None,
        "review": "",
        "watched_date": None,
        "content_html": _("This post could not be shown here."),
        "warning": "",
        # No address of its own, so nothing can be done to it from here.
        "note_id": "",
        "permalink": local_url,
        "origin_url": peer_link(minted),
        **NO_REACTIONS,
        **(reactions or {}),
        "replies": replies,
        "thread": thread or [],
        "created": created,
        "visibility": (visibility or "").lower(),
        "author": author or {},
        "local_href": "",
        "shared_by": shared_by or {},
        "answering": answering or {},
    }


def _costing_only_the_card(draw):
    """Draw what a post's shape lets through, and what is left of the card otherwise."""

    @wraps(draw)
    def card(obj, **asked):
        with costing_only_the_note(obj):
            return draw(obj, **asked)
        return _unreadable_card(obj, **asked)

    return card


@_costing_only_the_card
def build_card(
    obj: dict,
    *,
    movie=None,
    created=None,
    replies: int = 0,
    thread=None,
    visibility: str = "",
    author: dict | None = None,
    local_url: str = "",
    reactions: dict | None = None,
    shared_by: dict | None = None,
    answering: dict | None = None,
    list_preview: ListPreview | None = None,
) -> dict:
    """Return everything a card needs, read from the note's fields.

    ``movie`` is this server's row for the movie, when it has one.  Without it
    the note still names the movie it is about, and the card says so rather than
    falling back to printing the note's markup as a title.

    A note that is a TV entry rather than a movie one is drawn the same way, from
    the show/season/episode it names — the one shape both feeds and both pages
    read a card in.

    ``shared_by`` is whoever passed the post on, when it reached the reader that
    way. It says nothing about the post and everything about why it is here, so
    it is drawn above the card rather than inside it.

    ``answering`` is the post this one answers, as :func:`fedi.answers.answering`
    reads it — who was answered, what the conversation was about, and where it
    is read. Above the card for the same reason: a reply is not about the post
    it answers, it hangs from it.

    ``list_preview`` is what :func:`fedi.list_cards.list_previews` found of the
    list the note carries. A post carrying a list is drawn as the list when it is
    one of ours or this server holds the list; a peer's that it does not hold is
    drawn as the post it is, from its text.
    """
    envelope = list_envelope_in(obj)
    if envelope:
        if list_preview is not None:
            return {
                **_list_card(
                    obj,
                    preview=list_preview,
                    created=created,
                    replies=replies,
                    thread=thread,
                    visibility=visibility,
                    author=author,
                    local_url=local_url,
                    reactions=reactions,
                ),
                "shared_by": shared_by or {},
                "answering": answering or {},
            }
        # A film its description links to is not what the post is about.
        movie = None

    if movie is None and is_tv_note(obj):
        return {
            **_tv_card(
                obj,
                created=created,
                replies=replies,
                thread=thread,
                visibility=visibility,
                author=author,
                local_url=local_url,
                reactions=reactions,
            ),
            "shared_by": shared_by or {},
            "answering": answering or {},
        }

    action = note_action(obj)
    note_id = normalize_ap_id(obj.get("id") or "")
    movie_page = reverse("movie_details", args=[movie.id]) if movie else ""

    tag_name, tag_href = note_movie(obj)
    if movie:
        released = release_date_of(movie)
        year = released.year if released else None
        # Named as this server's catalogue names it, in the reader's language —
        # not in whatever language the note was written in.
        name = movie.display_title
        titled = f"{name} ({year})" if year else name
        # A movie held but not yet enriched carries no title of its own; the
        # peer's name for it keeps the card's link to our page from rendering
        # blank, which is the only thing that would send the reader off-site.
        headline = titled or tag_name
        title = name or tag_name
        details = _movie_details(movie)
        href = movie_page
    else:
        # Nothing of the film but the name the peer wrote on the note, which is
        # the title and the year together as they spelled them. Cutting a year
        # back out of that would be guessing at somebody else's punctuation.
        headline = title = tag_name
        year = None
        details = dict(NO_DETAILS)
        href = _peer_address(obj, tag_href, note_id)

    rating = rating_of(obj)
    review = note_review(obj)
    watched_date = note_watched_date(obj)

    # The sentence is shown when the card would otherwise have nothing to say:
    # a note we cannot classify, and a note whose fields are all empty — an
    # older peer's, or one from a server that never filled them in.
    speaks_for_itself = bool(headline or rating is not None or review or watched_date)
    content_html = ""
    if action == NOTE or not speaks_for_itself:
        content_html = mark_safe(
            localize_movie_links(sanitize_remote_html(obj.get("content") or ""), movie_page)
        )

    return {
        "action": action,
        "state": card_state(action),
        # A note reaching us from a server that knows nothing of films is about
        # no kind of thing at all, and says so rather than claiming to be a film
        # because this is the branch that draws one.
        "kind": MOVIE if movie or tag_name else "",
        "headline": headline,
        "title": title,
        "year": year,
        "details": details,
        "href": href,
        # A peer of ours attaches the poster to the post; a catalogue hangs it
        # on the work its ``tag`` names and attaches nothing.
        "poster": movie.poster_url_small if movie else _peer_poster(obj),
        "rating": rating,
        "review": review,
        "watched_date": watched_date,
        "watched_precision": note_watched_precision(obj),
        "content_html": content_html,
        "warning": content_warning(obj),
        **note_addresses(obj, local_url),
        **NO_REACTIONS,
        **(reactions or {}),
        "replies": replies,
        # The last few answers, when the page that built this loaded them. A
        # count says a conversation happened; these are the conversation.
        "thread": thread or [],
        # What the note says, not when the row landed here. A feed is still
        # ordered by arrival — what is new to this server is what a timeline is
        # for — but a post is dated by whoever wrote it.
        "created": note_published(obj, created),
        "visibility": shown_as(visibility, obj, ours=is_local_iri(obj.get("id"))),
        "author": author or {},
        # Empty unless this server holds the title, which is what tells a
        # permalink whether the trail may step through it. ``href`` cannot: it
        # falls back to the peer's own address, and a trail that walks off the
        # site is worse than one that stops.
        "local_href": movie_page,
        "shared_by": shared_by or {},
        "answering": answering or {},
    }


def _tv_card(
    obj: dict, *, created, replies, thread, visibility, author, local_url, reactions
) -> dict:
    """Return a card for a TV entry, drawn from the show/season/episode it names.

    Resolved to the local subject when this server holds it — so the card links
    to our page and shows our poster — and otherwise from the ``tag`` the note
    carries, the same fallback a movie card makes.
    """
    note_id = normalize_ap_id(obj.get("id") or "")
    subject = ensure_subject_from_note(obj)
    tag_href, tag_name = tv_reference(obj)
    if subject is not None:
        level = level_of(subject)
        show = show_of(subject, level)
        # A subject held but not yet enriched carries no title; fall back to the
        # peer's name so the card's link to our page is never blank.
        headline = _display_label(subject, level, show) or tag_name
        # The series is what the card names, at every level: a season of
        # Severance is Severance, and which season it was is stated beside the
        # title rather than folded into it.
        title = show.display_title or tag_name
        year = show.first_air_date.year if show.first_air_date else None
        details = _tv_details(subject, level, show)
        href = local_href = subject.get_absolute_url()
        # The series has a page of its own, and the title on the card is its
        # name — so that is where the name leads. What season or episode this
        # was is stated beside it, and that is what leads to the season or the
        # episode.
        show_href = show.get_absolute_url()
        poster = show.poster_url_card
        show_id = show.id
    else:
        said = note_subject(obj)
        level = said["level"]
        headline = title = tag_name
        year = None
        details = {
            **NO_DETAILS,
            "season_number": said["season_number"],
            "episode_number": said["episode_number"],
            "episode_code": episode_code(said["season_number"], said["episode_number"]),
        }
        href = _peer_address(obj, tag_href, note_id)
        local_href = ""
        # A series this server does not hold has no page here for its name to
        # open; the one address the note gives serves for both.
        show_href = ""
        show_id = None
        # As a film's card does it: a catalogue hangs the cover on the work its
        # ``tag`` names rather than attaching it to the post.
        poster = _peer_poster(obj)

    # Which episodes the sitting covered, read off the note rather than off the
    # subject. Three evenings on season one are three notes about the same
    # season, and this is the whole of what tells them apart.
    spans = watched_spans_of(obj)
    if spans:
        details = {
            **details,
            # Past a few stretches the sentence is a paragraph, and the count
            # says the evening well enough — the same cut the published note
            # makes, so a card and the sentence it was built from agree.
            "episode_spans": spans if len(spans) <= SPELLED_OUT_SPANS else [],
            "episodes_watched": episodes_in(spans),
            "furthest_episode": max((span["season_number"], span["last"]) for span in spans),
        }

    # What the badge qualifies is the title on the card, and a TV card names the
    # series at every level — the same reading the shelf this entry is filed on
    # is picked by, so the two cannot say different things about one note.
    state = WIRE_STATE_DISPLAY.get(tv_standing(obj), "")
    rating = rating_of(obj)
    review = note_review(obj)
    watched_date = note_watched_date(obj)
    published = note_published(obj, created)

    # The sentence is shown only when the card would otherwise say nothing — an
    # entry from a server that filled none of the fields in.
    speaks_for_itself = bool(headline or rating is not None or review or watched_date)
    content_html = ""
    if not speaks_for_itself:
        content_html = mark_safe(sanitize_remote_html(obj.get("content") or ""))

    return {
        "action": state or NOTE,
        "state": state,
        "kind": level,
        # A grade posted on a later day than the viewing it is about: the member
        # rating a season they finished last month, which "finished a season"
        # would announce as tonight's news.
        "rated_later": _rated_later(obj, rating, watched_date, published),
        "headline": headline,
        "title": title,
        "year": year,
        "details": details,
        "href": href,
        # Where the name goes, when that is not where the subject goes.
        "show_href": show_href,
        # Which of this server's series it is about, for the spoiler guard to
        # read the reader's place in; none when the series is not held here,
        # since nobody here can be watching one we do not have.
        "show_id": show_id,
        "poster": poster,
        "rating": rating,
        "review": review,
        "watched_date": watched_date,
        "watched_precision": note_watched_precision(obj),
        "content_html": content_html,
        "warning": content_warning(obj),
        **note_addresses(obj, local_url),
        **NO_REACTIONS,
        **(reactions or {}),
        "replies": replies,
        # The last few answers, when the page that built this loaded them. A
        # count says a conversation happened; these are the conversation.
        "thread": thread or [],
        # What the note says, not when the row landed here. A feed is still
        # ordered by arrival — what is new to this server is what a timeline is
        # for — but a post is dated by whoever wrote it.
        "created": published,
        "visibility": shown_as(visibility, obj, ours=is_local_iri(obj.get("id"))),
        "author": author or {},
        # See the movie card: empty when the show is not one of ours.
        "local_href": local_href,
    }


def our_list_href(envelope: dict) -> str:
    """Return the path of one of our lists from the envelope its post carries, or ``""``.

    Only ever an address of this server's: no link a peer supplied becomes a card's.
    """
    href = envelope.get("href")
    return urlparse(href).path if isinstance(href, str) and is_local_iri(href) else ""


def list_count(envelope: dict) -> int:
    """Return how many titles a list's envelope says it holds."""
    total = envelope.get("totalItems")
    return total if isinstance(total, int) and total >= 0 else 0


def _list_card(
    obj: dict,
    *,
    preview,
    created,
    replies,
    thread,
    visibility,
    author,
    local_url,
    reactions,
) -> dict:
    """Return a card for a post carrying a list: its name, its count, its first posters."""
    title, href, count, posters, reading = (
        preview.name,
        preview.href,
        preview.count,
        preview.posters,
        preview.reading,
    )
    warning = content_warning(obj)
    return {
        "action": LIST,
        "state": "",
        "kind": LIST,
        # The name is its author's words, and a warning they put over the post
        # covers it: a page's title and trail would draw it outside the fold.
        "headline": "" if warning else title,
        "title": title,
        "year": None,
        "details": dict(NO_DETAILS),
        "href": href,
        "count": count,
        "posters": posters,
        "reading": reading,
        # What a peer's list holds besides films and whole series, which a
        # count of titles alone would pass off as an empty or short list.
        "left_out": preview.left_out,
        "unreadable": preview.unreadable,
        "host": preview.host,
        "poster": posters[0]["url"] if posters else "",
        "rating": None,
        "review": "",
        "watched_date": None,
        "content_html": "",
        "warning": warning,
        **note_addresses(obj, local_url),
        **NO_REACTIONS,
        **(reactions or {}),
        "replies": replies,
        "thread": thread or [],
        # Dated by the list, as the post is: no edit brings it back up.
        "created": note_published(obj, created),
        "visibility": shown_as(visibility, obj, ours=is_local_iri(obj.get("id"))),
        "author": author or {},
        # The trail of the post's own page steps through the list.
        "local_href": href,
    }


def local_author(username: str, *, display_name: str = "", avatar: str = "") -> dict:
    """Return how a card names one of this server's own accounts."""
    if not username:
        return {}
    return {
        # No host: an account of ours is named here the way it is named
        # everywhere else on the site, and the host would be the site itself.
        "handle": f"@{username}",
        "name": display_name or username,
        "url": reverse("actor", args=[username]),
        "avatar": avatar or "",
        "is_local": True,
    }


def remote_author(
    actor_id: str | None,
    username: str | None,
    *,
    display_name: str = "",
    avatar: str = "",
) -> dict:
    """Return how a card names a peer's account.

    The host is part of the handle here and not on a local one: two people can
    hold the same name on two servers, and a feed that mixes both is exactly
    where telling them apart matters.
    """
    if not username:
        return {}
    host = urlparse(actor_id or "").hostname or ""
    return {
        "handle": f"@{username}@{host}" if host else f"@{username}",
        "name": display_name or username,
        # Their page on this server, so reading a peer never leaves the site.
        "url": remote_profile_url(host, username) if host else "",
        "avatar": peer_link(avatar),
        "is_local": False,
    }
