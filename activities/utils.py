from __future__ import annotations

from math import floor

import bleach
from django.utils import timezone
from django.utils.html import escape

from fedi.utils import absolute_url

ALLOWED_TAGS = ["a", "p", "br", "strong", "em", "span"]
ALLOWED_ATTRS = {
    "a": ["href", "rel", "target", "class"],
    "span": ["class"],
    "p": ["class"],
}

_cleaner = bleach.Cleaner(tags=ALLOWED_TAGS, attributes=ALLOWED_ATTRS, strip=True)


def build_activity_content(watched) -> str:
    """Return sanitized HTML content for a Watched activity.

    ``watched`` is expected to be an instance of ``movies.models.Watched``.
    """
    movie = watched.movie
    title = escape(movie.title)
    year = ""
    if movie.release_date:
        year = getattr(movie.release_date, "year", "")
    movie_url = absolute_url(f"/movies/details/{movie.id}/")

    parts: list[str] = []

    review_date = timezone.now().date()
    activity = getattr(watched, "activity", None)
    if getattr(activity, "created_at", None):
        review_date = activity.created_at.date()

    if watched.watched_date:
        watch_date = watched.watched_date.date()
        parts.append(
            f'Watched <a href="{movie_url}">{title} ({year})</a> on {watch_date.isoformat()}.'
        )
    else:
        parts.append(f'Watched <a href="{movie_url}">{title} ({year})</a>.')

    if watched.rating is not None:
        rating = watched.rating
        stars = "⭐️" * int(floor(rating))
        if rating - floor(rating) >= 0.5:
            stars += "½"
        parts.append(f"Rated {rating}/5 {stars}")

    if watched.review:
        review = escape(watched.review).replace("\n", "<br>")
        parts.append(f"<p>{review}</p>")

    tags = ["#Movie"]
    if watched.watched_date:
        tags.append("#Watched")
    if watched.rating is not None:
        tags.append("#Rated")
    parts.append(" ".join(tags))

    html = "<br>".join(parts)
    return _cleaner.clean(html)


def build_tv_activity_content(
    *, label: str, url: str, verb: str, rating=None, review: str = "", watched_date=None
) -> str:
    """Return sanitized HTML content for a TV mark — a shelf change or a viewing.

    The sentence is written for a reader on a server that knows nothing of shows:
    it names the subject, spells the grade in stars and ends on hashtags, because
    ``content`` is all such a server renders. A MovieBuff peer reads the note's
    fields instead. ``verb`` is the standing the mark records (``Watched``,
    ``Want to watch``…); ``url`` is the absolute address of the subject's page.
    """
    label_html = escape(label)
    parts: list[str] = []
    if watched_date:
        parts.append(
            f'{verb} <a href="{url}">{label_html}</a> on {watched_date.isoformat()}.'
        )
    else:
        parts.append(f'{verb} <a href="{url}">{label_html}</a>.')

    if rating is not None:
        stars = "⭐️" * int(floor(rating))
        if rating - floor(rating) >= 0.5:
            stars += "½"
        parts.append(f"Rated {rating}/5 {stars}")

    if review:
        parts.append(f"<p>{escape(review).replace(chr(10), '<br>')}</p>")

    tags = ["#TV"]
    if watched_date:
        tags.append("#Watched")
    if rating is not None:
        tags.append("#Rated")
    parts.append(" ".join(tags))

    return _cleaner.clean("<br>".join(parts))
