from __future__ import annotations

from math import floor

import bleach
from django.utils.html import escape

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
    """Return the words an entry is filed under, in one place for both domains.

    The sentence links them and the note declares them, and the two have to be
    the same words — a post filed under something it never said, or saying
    something it is not filed under, is worse than one with no hashtags at all.
    """
    names = [kind]
    if watched:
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


def build_activity_content(watched, *, verb: str = "Watched") -> str:
    """Return sanitized HTML content for a Watched activity.

    ``watched`` is expected to be an instance of ``movies.models.Watched``; ``verb``
    opens the sentence, "Rewatched" for a viewing that is not the member's first.
    """
    movie = watched.movie
    title = escape(movie.title)
    year = ""
    if movie.release_date:
        year = getattr(movie.release_date, "year", "")
    movie_url = absolute_url(f"/movies/details/{movie.id}/")

    parts: list[str] = []

    # The sentence a Mastodon reader actually sees, so it says the member's day
    # rather than the one UTC was on when the row was read back, and no more
    # precisely than the member gave it.
    when = on_the_wire(watched.watched_date, watched.watched_precision)
    parts.append(f'{verb} <a href="{movie_url}">{title} ({year})</a>{f" {when}" if when else ""}.')

    if watched.rating is not None:
        rating = watched.rating
        stars = "⭐️" * int(floor(rating))
        if rating - floor(rating) >= 0.5:
            stars += "½"
        parts.append(f"Rated {rating}/5 {stars}")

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
    """Return sanitized HTML content for a TV entry — a shelf change or a viewing.

    The sentence is written for a reader on a server that knows nothing of shows:
    it names the subject, spells the grade in stars and ends on hashtags, because
    ``content`` is all such a server renders. A MovieBuff peer reads the note's
    fields instead. ``verb`` is the standing the entry records (``Watched``,
    ``Want to watch``…); ``url`` is the absolute address of the subject's page;
    ``when`` is the date as :func:`~moviebuff.viewing_dates.on_the_wire` spells it,
    and ``watched`` says the entry is a viewing rather than a standing.
    ``graded_in_sentence`` puts the grade in the opening sentence, for a note
    whose verb is the grading itself: "Rated … 3.5/5" said once, not twice.
    """
    label_html = escape(label)
    graded = ""
    if rating is not None:
        stars = "⭐️" * int(floor(rating))
        if rating - floor(rating) >= 0.5:
            stars += "½"
        graded = f"{rating}/5 {stars}"
    said_after = f" {graded}" if graded and graded_in_sentence else f" {when}" if when else ""
    parts = [f'{verb} <a href="{url}">{label_html}</a>{said_after}.']

    if graded and not graded_in_sentence:
        parts.append(f"Rated {graded}")

    if review:
        parts.append(f"<p>{escape(review).replace(chr(10), '<br>')}</p>")

    parts.append(hashtag_html(hashtags_for("TV", watched=watched, rating=rating)))

    return _cleaner.clean("<br>".join(parts))
