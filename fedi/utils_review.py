from django.utils.html import escape

from .utils import absolute_url


def build_review_content(movie, watched):
    """Build HTML content for a review note."""
    url = absolute_url(f"/movies/details/{movie.id}")
    parts = []
    if watched.review:
        parts.append(escape(watched.review))
    if watched.rating is not None:
        parts.append(f"⭐ {watched.rating}/5")
    if watched.watched_date:
        parts.append(f"#{watched.watched_date.date().isoformat()}")
    parts.append(f'<a href="{url}">Read on MovieBuff</a>')
    return " ".join(parts)
