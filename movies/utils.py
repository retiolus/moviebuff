from urllib.parse import urlparse
from django.utils.html import escape


def tmdb_poster_url(poster_path, size="w185"):
    """Return a HTTPS TMDB poster URL for a given poster path.

    If ``poster_path`` is empty, return an empty string.
    ``poster_path`` can be either the raw path from TMDB or a full URL.
    """
    if not poster_path:
        return ""
    if poster_path.startswith("http://") or poster_path.startswith("https://"):
        path = urlparse(poster_path).path
        poster_path = "/" + path.split("/")[-1]
    if not poster_path.startswith("/"):
        poster_path = "/" + poster_path
    return f"https://image.tmdb.org/t/p/{size}{poster_path}"


def review_content(watched, url):
    """Build HTML for a review note.

    Combines the review text, rating and watched date tag into a single
    HTML string. ``watched`` is a ``Watched`` instance and ``url`` points to
    the MovieBuff details page.
    """
    parts = []
    if watched.review:
        parts.append(escape(watched.review))
    if watched.rating is not None:
        parts.append(f"⭐ {watched.rating}/5")
    if watched.watched_date:
        parts.append(f"#{watched.watched_date.date().isoformat()}")
    parts.append(f'<a href="{url}">Read on MovieBuff</a>')
    return " ".join(parts)
