from __future__ import annotations

from math import floor

import bleach
from django.utils.html import escape
from django.utils.translation import gettext, pgettext

from fedi.services.notes import hashtag_href
from fedi.utils import absolute_url
from moviebuff.viewing_dates import on_the_wire

ALLOWED_TAGS = ["a", "p", "br", "strong", "em", "span"]
ALLOWED_ATTRS = {
    "a": ["href", "rel", "target", "class"],
    "span": ["class"],
    "p": ["class"],
}

_cleaner = bleach.Cleaner(tags=ALLOWED_TAGS, attributes=ALLOWED_ATTRS, strip=True)


def hashtags_for(kind: str, *, watched=False, rating=None) -> list[str]:
    """Return the words an entry is filed under, shared by both domains.

    Sentence and note must declare the same hashtags: a mismatch is worse than none.
    """
    names = [kind]
    if watched:
        names.append("Watched")
    if rating is not None:
        names.append("Rated")
    return names


def hashtag_html(names) -> str:
    """Return those words as hashtag links."""
    return " ".join(
        f'<a href="{hashtag_href(name)}" class="mention hashtag" rel="tag">#{name}</a>'
        for name in names
    )


def stars_of(rating: float) -> str:
    stars = "⭐️" * int(floor(rating))
    if rating - floor(rating) >= 0.5:
        stars += "½"
    return stars


def rated_line(rating: float) -> str:
    return gettext("Rated %(rating)s/5 %(stars)s") % {"rating": rating, "stars": stars_of(rating)}


def spoiler_warning(subject: str) -> str:
    """Return the content warning a review that spoils ``subject`` is folded under."""
    return pgettext("content warning", "Spoiler: %(subject)s") % {"subject": subject}


def build_activity_content(watched, *, verb: str = "Watched") -> str:
    """Return sanitized HTML content for a Watched activity; ``verb`` is "Rewatched" after a first
    viewing.
    """
    movie = watched.movie
    title = escape(movie.title)
    year = ""
    if movie.release_date:
        year = getattr(movie.release_date, "year", "")
    movie_url = absolute_url(f"/movies/details/{movie.id}/")

    parts: list[str] = []

    # The sentence says the member's day, not the UTC one, and no more precisely than they gave
    # it.
    when = on_the_wire(watched.watched_date, watched.watched_precision)
    parts.append(f'{verb} <a href="{movie_url}">{title} ({year})</a>{f" {when}" if when else ""}.')

    if watched.rating is not None:
        parts.append(rated_line(watched.rating))

    if watched.review:
        review = escape(watched.review).replace("\n", "<br>")
        parts.append(f"<p>{review}</p>")

    parts.append(hashtag_html(hashtags_for("Movie", watched=True, rating=watched.rating)))

    html = "<br>".join(parts)
    return _cleaner.clean(html)


def build_tv_activity_content(
    *,
    label: str,
    url: str,
    verb: str,
    rating=None,
    review: str = "",
    when: str = "",
    watched=False,
    graded_in_sentence=False,
) -> str:
    """Return sanitized HTML content for a TV entry: a shelf change or a viewing.

    A non-MovieBuff server renders only this sentence: subject, grade in stars, hashtags.
    """
    label_html = escape(label)
    graded = ""
    if rating is not None:
        graded = f"{rating}/5 {stars_of(rating)}"
    said_after = f" {graded}" if graded and graded_in_sentence else f" {when}" if when else ""
    parts = [f'{verb} <a href="{url}">{label_html}</a>{said_after}.']

    if graded and not graded_in_sentence:
        parts.append(rated_line(rating))

    if review:
        parts.append(f"<p>{escape(review).replace(chr(10), '<br>')}</p>")

    parts.append(hashtag_html(hashtags_for("TV", watched=watched, rating=rating)))

    return _cleaner.clean("<br>".join(parts))
