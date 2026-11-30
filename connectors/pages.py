"""Pages of other services named in files members upload, kept only when plainly theirs."""

import re
from urllib.parse import urlsplit

# A bare host: no account, port or character a browser would read another way than Python.
_BARE_HOST = re.compile(r"[A-Za-z0-9.-]+")


def on_hosts(host: str, hosts) -> bool:
    """Whether ``host`` is one of ``hosts`` or below one, ``www.`` aside."""
    host = host.lower().removeprefix("www.")
    return any(host == own or host.endswith(f".{own}") for own in hosts)


def page_on(url: str, hosts) -> str:
    """Return ``url`` if it is an ``https`` page on one of ``hosts``, else ``""``."""
    if not url or not url.isprintable() or any(char.isspace() for char in url):
        return ""
    try:
        parts = urlsplit(url)
    except ValueError:
        return ""
    if parts.scheme != "https" or not _BARE_HOST.fullmatch(parts.netloc):
        return ""
    return url if on_hosts(parts.netloc, hosts) else ""
