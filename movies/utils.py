from urllib.parse import urlparse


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
