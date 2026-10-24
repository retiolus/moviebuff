from __future__ import annotations

from math import floor

import bleach
from django.utils import timezone
from django.utils.html import escape

from fedi.services.notes import hashtag_href
from fedi.utils import absolute_url

ALLOWED_TAGS = ["a", "p", "br", "strong", "em", "span"]
ALLOWED_ATTRS = {
    "a": ["href", "rel", "target", "class"],
    "span": ["class"],
    "p": ["class"],
}

_cleaner = bleach.Cleaner(tags=ALLOWED_TAGS, attributes=ALLOWED_ATTRS, strip=True)


def hashtags_for(kind: str, *, watched_date=None, rating=None) -> list[str]:
    """Return the words an entry is filed under, in one place for both domains.

    The sentence links them and the note declares them, and the two have to be
    the same words — a post filed under something it never said, or saying
    something it is not filed under, is worse than one with no hashtags at all.
    """
    names = [kind]
    if watched_date:
        names.append("Watched")
    if rating is not None:
        names.append("Rated")
    return names


def hashtag_html(names) -> str:
    """Return those words as the links a hashtag has to be to read as one."""
    return " ".join(
        f'<a href="{hashtag_href(name)}" class="mention hashtag" rel="tag">#{name}</a>'
        for name in names
    )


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

    if watched.watched_date:
        # The sentence a Mastodon reader actually sees, so it says the member's
        # day rather than the one UTC was on when the row was read back.
        watch_date = timezone.localdate(watched.watched_date)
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

    parts.append(
        hashtag_html(
            hashtags_for("Movie", watched_date=watched.watched_date, rating=watched.rating)
        )
    )

    html = "<br>".join(parts)
    return _cleaner.clean(html)


def build_tv_activity_content(
    *, label: str, url: str, verb: str, rating=None, review: str = "", watched_date=None
) -> str:
    """Return sanitized HTML content for a TV entry — a shelf change or a viewing.

    The sentence is written for a reader on a server that knows nothing of shows:
    it names the subject, spells the grade in stars and ends on hashtags, because
    ``content`` is all such a server renders. A MovieBuff peer reads the note's
    fields instead. ``verb`` is the standing the entry records (``Watched``,
    ``Want to watch``…); ``url`` is the absolute address of the subject's page.
    """
    label_html = escape(label)
    parts: list[str] = []
    if watched_date:
        parts.append(f'{verb} <a href="{url}">{label_html}</a> on {watched_date.isoformat()}.')
    else:
        parts.append(f'{verb} <a href="{url}">{label_html}</a>.')

    if rating is not None:
        stars = "⭐️" * int(floor(rating))
        if rating - floor(rating) >= 0.5:
            stars += "½"
        parts.append(f"Rated {rating}/5 {stars}")

    if review:
        parts.append(f"<p>{escape(review).replace(chr(10), '<br>')}</p>")

    parts.append(hashtag_html(hashtags_for("TV", watched_date=watched_date, rating=rating)))

    return _cleaner.clean("<br>".join(parts))
