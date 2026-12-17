"""What a card shows, as opposed to what a note says to the Fediverse.

Between MovieBuff servers a card comes from the note's own fields, not its ``content`` sentence.
"""

from __future__ import annotations

import calendar
import re
from datetime import UTC, datetime, time
from functools import wraps
from html import unescape
from typing import TYPE_CHECKING
from urllib.parse import urlparse

from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime
from django.utils.html import strip_tags
from django.utils.safestring import mark_safe
from django.utils.translation import gettext as _

from moviebuff.viewing_dates import Precision

from .audience import shown_as
from .services.markup import links_here, mentioned_names
from .services.movies import (
    ACTION_FIELD,
    KNOWN_ACTIONS,
    MOVIE_TYPE,
    WATCHED,
    WATCHING,
    WATCHLIST,
    precision_said,
    rating_of,
    release_date_of,
    review_of,
    watched_date_of,
)
from .services.pieces import (
    WIRE_DROPPED,
    content_warning,
    list_envelope_in,
    mark_in,
    tag_image,
    tags_in,
)
from .services.recap_pieces import recap_in, recap_pictures, without_the_link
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
    names_only_the_number,
    note_subject,
    rated_or_reviewed,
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

NOTE = "note"
LIST = "list"
RECAP = "recap"

# Notes without ``ACTION_FIELD`` say it only in the sentence: matched on the first line alone, as
# a review may repeat the words.
_LEGACY_DATE = re.compile(r"\bon (\d{4}-\d{2}-\d{2})\.")
# A month- or year-dated viewing still carries a day in ``startTime`` and says how rough it is
# in its sentence alone: "… in March 2015." See :func:`moviebuff.viewing_dates.on_the_wire`.
_ROUGH_DATE = re.compile(rf"</a> in (?:({'|'.join(calendar.month_name[1:])}) )?\d{{4}}\.")
_LINE_END = re.compile(r"<br\s*/?>|</p>")


def _first_line(content) -> str:
    return _LINE_END.split(content, 1)[0] if isinstance(content, str) else ""


def _says(sanitized_html: str, text: str) -> bool:
    """Whether sanitized markup already carries a plain text, spacing aside."""
    said = " ".join(unescape(strip_tags(sanitized_html)).split())
    return " ".join(text.split()) in said


# Where a shelf standing puts a title on a poster's page; one table for both kinds,
# a catalogue peer says a film's standing in the same four words.
_SHELF_ACTIONS = {
    WIRE_WISHLIST: WATCHLIST,
    # A run under way is its own shelf: filing "progress" as "complete" would put most airing series
    # among the finished.
    WIRE_PROGRESS: WATCHING,
    WIRE_COMPLETE: WATCHED,
}


# A film has no middle; NeoDB may still say "progress" about one, which is filed as watched.
_MOVIE_SHELF_ACTIONS = {**_SHELF_ACTIONS, WIRE_PROGRESS: WATCHED}


def tv_standing(obj: dict) -> str:
    """Return where the series a TV entry is about stands, in the wire's words.

    An episode's own ``watchState`` is always "complete"; the series' standing is in ``tv.stands``.
    """
    return stands_of(obj) or watch_state_of(obj)


def note_action(obj: dict) -> str:
    """Return what the note records: a viewing, a watchlist entry, a list, or neither.

    A list is read first: its post opens on the title, and "Movies I watched" would file a viewing.
    """
    if list_envelope_in(obj):
        return LIST
    # "Want to watch X" holds neither word the sentence is searched for: read the field.
    if is_tv_note(obj):
        return _SHELF_ACTIONS.get(tv_standing(obj), NOTE)
    declared = obj.get(ACTION_FIELD)
    if isinstance(declared, str) and declared.lower() in KNOWN_ACTIONS:
        return declared.lower()
    # A catalogue peer files a film on a shelf without a word of ours, in its author's language;
    # a film given up on no shelf, whatever its title says.
    status = mark_in(obj).status
    if status:
        return _MOVIE_SHELF_ACTIONS.get(status, NOTE)
    opening = _first_line(obj.get("content")).lower()
    if "watchlist" in opening:
        return WATCHLIST
    if "watched" in opening:
        return WATCHED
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
    """How precise the day :func:`note_watched_date` read is: ``startTimePrecision`` or the text."""
    said = precision_said(obj)
    if said:
        return said
    match = _ROUGH_DATE.search(_first_line(obj.get("content")))
    if match is None:
        return Precision.DAY
    return Precision.MONTH if match.group(1) else Precision.YEAR


def _start_moment(obj: dict):
    """The note's ``startTime`` as an aware moment, or ``None`` when it names no clock."""
    raw = obj.get("startTime")
    try:
        moment = parse_datetime(raw) if isinstance(raw, str) else None
    except ValueError:
        return None
    return moment if moment is not None and timezone.is_aware(moment) else None


def note_seen_at(obj: dict) -> datetime | None:
    """When the note says its title was seen, as a moment to sort by, or ``None``."""
    moment = _start_moment(obj)
    if moment is not None:
        return moment
    day = note_watched_date(obj)
    return datetime.combine(day, time.min, tzinfo=UTC) if day is not None else None


def note_moment(obj: dict):
    """Where a note stands in time, as something a shelf can be ordered by.

    The day seen, else the day posted, else ``None``; a day becomes a moment to sort.
    """
    day = note_watched_date(obj)
    if day is not None:
        return datetime.combine(day, time.min, tzinfo=UTC)
    return peer_moment(obj.get("published"))


def _rated_later(obj: dict, rating, watched_date, published) -> bool:
    """Whether a grade was posted on a later day than the viewing it is about.

    Both days read on the note's own clock: ``startTime`` carries the author's offset.
    """
    if rating is None or watched_date is None or published is None:
        return False
    moment = _start_moment(obj)
    if moment is not None:
        return published.astimezone(moment.tzinfo).date() > moment.date()
    return timezone.localdate(published) > watched_date


def note_published(obj: dict, received=None):
    """When the note says it was written, not when this server first saw it.

    Never later than it arrived: a claim to have been written tomorrow is already disproved.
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

    ``movie_tag`` puts both on every note we emit, so a movie not held locally can still be named.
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

    Three states (seen, under way, on the list); a film has no middle, and one given up is
    said by ``build_card``.
    """
    return action if action in (WATCHED, WATCHING, WATCHLIST) else ""


# What a card is about: a film or a series level, named as ``level_of`` names them.
MOVIE = "movie"

# The facts a card states beside the title. Not the kind of thing: the byline sentence says that.
NO_DETAILS = {
    "runtime": None,
    "genre": "",
    "season_number": None,
    "episode_number": None,
    "episode_name": "",
    "episode_code": "",
    "episode_count": None,
    # What a sitting covered, off the note never the subject: a season is as long as ever.
    "episode_spans": [],
    "episodes_watched": None,
    # The last episode a sitting reached, as (season, episode); ``episode_spans`` is emptied past a
    # few.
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


def _tv_details(subject, level, show) -> dict:
    """Return what a card states about a show, a season or an episode."""
    if level == "season":
        return {
            **NO_DETAILS,
            "season_number": subject.season_number,
            # Zero is what the row holds until TMDB has spoken.
            "episode_count": subject.episode_count or None,
        }
    if level == "episode":
        number = subject.season.season_number
        return {
            **NO_DETAILS,
            "season_number": number,
            "episode_number": subject.episode_number,
            # Dropped when it repeats the number: TMDB fills an untitled episode in as "Episode 8".
            "episode_name": (
                "" if names_only_the_number(subject.name, subject.episode_number) else subject.name
            ),
            "episode_code": episode_code(number, subject.episode_number),
        }
    genres = show.genres or []
    return {**NO_DETAILS, "genre": genres[0] if genres else ""}


# What a post has before anybody counted; a card falls back to these rather than blanks printing
# "None".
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

    One of ours is both; a peer's copy has our page for it (replies and likes) and the original.
    """
    # The address the card carries is the one the tables are keyed on; the peer's spelling is only
    # for sending a reader.
    minted = obj.get("id") or ""
    note_id = normalize_ap_id(minted)
    if is_local_iri(note_id):
        return {"note_id": note_id, "permalink": note_id, "origin_url": "", "origin_host": ""}
    origin = peer_link(obj.get("url")) or peer_link(minted)
    return {
        "note_id": note_id,
        "permalink": local_url,
        "origin_url": origin,
        "origin_host": urlparse(origin).hostname or "",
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

    The wire twin :func:`fedi.services.tv.tv_subject_label` must not change with the reader.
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
    origin = peer_link(minted)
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
        "note_id": "",
        "permalink": local_url,
        "origin_url": origin,
        "origin_host": urlparse(origin).hostname or "",
        **NO_REACTIONS,
        **(reactions or {}),
        "replies": replies,
        "thread": thread or [],
        "created": created,
        "visibility": (visibility or "").lower(),
        "author": author or {},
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

    ``movie`` is this server's row, if any; ``shared_by`` and ``answering`` draw above the card.
    """
    recap = recap_in(obj)
    if recap:
        return {
            **_recap_card(
                obj,
                recap,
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
    # No film is given up here, so it is filed nowhere; a card naming one still says so.
    given_up = action == NOTE and bool(movie or tag_name) and mark_in(obj).status == WIRE_DROPPED
    if movie:
        released = release_date_of(movie)
        year = released.year if released else None
        # Named as this server's catalogue names it, in the reader's language.
        name = movie.display_title
        titled = f"{name} ({year})" if year else name
        # A held movie not yet enriched has no title; the peer's name keeps the link from rendering
        # blank.
        headline = titled or tag_name
        title = name or tag_name
        details = _movie_details(movie)
        href = movie_page
    else:
        # Only the peer's name, title and year as they wrote them; cutting the year out would guess
        # their punctuation.
        headline = title = tag_name
        year = None
        details = dict(NO_DETAILS)
        href = _peer_address(obj, tag_href, note_id)

    rating = rating_of(obj)
    review = note_review(obj)
    watched_date = note_watched_date(obj)

    # The sentence shows when the card would say nothing: an unclassifiable note, or one whose
    # fields are empty.
    speaks_for_itself = bool(headline or rating is not None or review or watched_date)
    content_html = ""
    if (action == NOTE and not given_up) or not speaks_for_itself:
        content_html = mark_safe(
            links_here(
                localize_movie_links(sanitize_remote_html(obj.get("content") or ""), movie_page),
                obj.get("tag"),
            )
        )
        if review and _says(content_html, review):
            # A catalogue peer's sentence already quotes the comment it attaches.
            review = ""

    return {
        "action": action,
        "state": WIRE_STATE_DISPLAY[WIRE_DROPPED] if given_up else card_state(action),
        # A note from a server that knows no films is about no kind of thing.
        "kind": MOVIE if movie or tag_name else "",
        "headline": headline,
        "title": title,
        "year": year,
        "details": details,
        "href": href,
        # A peer attaches the poster to the post; a catalogue hangs it on the work its ``tag``
        # names.
        "poster": movie.poster_url_small if movie else _peer_poster(obj),
        "rating": rating,
        "review": review,
        "mentioned": mentioned_names(obj),
        "watched_date": watched_date,
        "watched_precision": note_watched_precision(obj),
        "content_html": content_html,
        "warning": content_warning(obj),
        **note_addresses(obj, local_url),
        **NO_REACTIONS,
        **(reactions or {}),
        "replies": replies,
        "thread": thread or [],
        # Dated by whoever wrote it; a feed is still ordered by arrival.
        "created": note_published(obj, created),
        "visibility": shown_as(visibility, obj, ours=is_local_iri(obj.get("id"))),
        "author": author or {},
        "shared_by": shared_by or {},
        "answering": answering or {},
    }


def _tv_card(
    obj: dict, *, created, replies, thread, visibility, author, local_url, reactions
) -> dict:
    """Return a card for a TV entry, drawn from the show/season/episode it names.

    Resolved to the local subject when held, else from the note's ``tag``, as a movie card does.
    """
    note_id = normalize_ap_id(obj.get("id") or "")
    subject = ensure_subject_from_note(obj)
    tag_href, tag_name = tv_reference(obj)
    if subject is not None:
        level = level_of(subject)
        show = show_of(subject, level)
        # A held but unenriched subject has no title; the peer's name keeps the link from rendering
        # blank.
        headline = _display_label(subject, level, show) or tag_name
        # The series is what the card names at every level; the season or episode is stated beside
        # it.
        title = show.display_title or tag_name
        year = show.first_air_date.year if show.first_air_date else None
        details = _tv_details(subject, level, show)
        href = subject.get_absolute_url()
        # The title leads to the series page; the season or episode chip leads to that level.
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
        # A series not held has no page here: the one address the note gives serves for both.
        show_href = ""
        show_id = None
        # As a film's card: a catalogue hangs the cover on the work its ``tag`` names.
        poster = _peer_poster(obj)

    # Which episodes the sitting covered, from the note: three evenings on one season are three
    # notes.
    spans = watched_spans_of(obj)
    if spans:
        details = {
            **details,
            # Past a few stretches the count says it, as in the published note's sentence.
            "episode_spans": spans if len(spans) <= SPELLED_OUT_SPANS else [],
            "episodes_watched": episodes_in(spans),
            "furthest_episode": max((span["season_number"], span["last"]) for span in spans),
        }

    # The badge qualifies the series, at every level: the same reading picks the shelf, so they
    # cannot disagree.
    state = WIRE_STATE_DISPLAY.get(tv_standing(obj), "")
    rating = rating_of(obj)
    review = note_review(obj)
    watched_date = note_watched_date(obj)
    published = note_published(obj, created)

    # The sentence shows only when the card would say nothing: a server that filled no field.
    speaks_for_itself = bool(headline or rating is not None or review or watched_date)
    content_html = ""
    if not speaks_for_itself:
        content_html = mark_safe(
            links_here(sanitize_remote_html(obj.get("content") or ""), obj.get("tag"))
        )

    return {
        "action": state or NOTE,
        "state": state,
        "kind": level,
        # A grade posted on a later day than the viewing: rating last month's season is not
        # tonight's news.
        "rated_later": _rated_later(obj, rating, watched_date, published),
        # A grade or words on something already finished: a rating or review, not another finish.
        "afterwards": rated_or_reviewed(obj),
        "headline": headline,
        "title": title,
        "year": year,
        "details": details,
        "href": href,
        "show_href": show_href,
        # This server's series, for the spoiler guard; none when not held, as nobody here can be
        # watching it.
        "show_id": show_id,
        "poster": poster,
        "rating": rating,
        "review": review,
        "mentioned": mentioned_names(obj),
        "watched_date": watched_date,
        "watched_precision": note_watched_precision(obj),
        "content_html": content_html,
        "warning": content_warning(obj),
        **note_addresses(obj, local_url),
        **NO_REACTIONS,
        **(reactions or {}),
        "replies": replies,
        "thread": thread or [],
        # Dated by whoever wrote it; a feed is still ordered by arrival.
        "created": published,
        "visibility": shown_as(visibility, obj, ours=is_local_iri(obj.get("id"))),
        "author": author or {},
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
        # The name is its author's words, covered by any warning: a page title would draw it outside
        # the fold.
        "headline": "" if warning else title,
        "title": title,
        "year": None,
        "details": dict(NO_DETAILS),
        "href": href,
        "count": count,
        "posters": posters,
        "reading": reading,
        # What a peer's list holds besides films and series, which a count alone would pass off as
        # short.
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
        # Dated by the list, as the post is.
        "created": note_published(obj, created),
        "visibility": shown_as(visibility, obj, ours=is_local_iri(obj.get("id"))),
        "author": author or {},
    }


def _recap_card(
    obj: dict,
    recap: dict,
    *,
    created,
    replies,
    thread,
    visibility,
    author,
    local_url,
    reactions,
) -> dict:
    """Return a card for a post sharing a year's recap: the words, the year, the pictures."""
    words = without_the_link(sanitize_remote_html(obj.get("content") or ""), recap["href"])
    return {
        "action": RECAP,
        "state": "",
        "kind": RECAP,
        "headline": "",
        "title": "",
        "year": recap["year"],
        "details": dict(NO_DETAILS),
        "href": recap["href"],
        "elsewhere": not is_local_iri(recap["href"]),
        "pictures": recap_pictures(obj),
        "poster": "",
        "rating": None,
        "review": "",
        "watched_date": None,
        "content_html": mark_safe(links_here(words, obj.get("tag"))),
        "warning": content_warning(obj),
        **note_addresses(obj, local_url),
        **NO_REACTIONS,
        **(reactions or {}),
        "replies": replies,
        "thread": thread or [],
        "created": note_published(obj, created),
        "visibility": shown_as(visibility, obj, ours=is_local_iri(obj.get("id"))),
        "author": author or {},
    }


def local_author(username: str, *, display_name: str = "", avatar: str = "") -> dict:
    """Return how a card names one of this server's own accounts."""
    if not username:
        return {}
    return {
        # No host: an account of ours is named as everywhere else on the site.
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

    The host is part of the handle: two people can hold the same name on two servers.
    """
    if not username:
        return {}
    host = urlparse(actor_id or "").hostname or ""
    return {
        "handle": f"@{username}@{host}" if host else f"@{username}",
        "name": display_name or username,
        "url": remote_profile_url(host, username) if host else "",
        "avatar": peer_link(avatar),
        "is_local": False,
    }
