"""What a member's list of notified devices calls each of them.

A device is known by the User-Agent its browser sent when it subscribed, which
names everything a browser claims to be: read whole, every one of them is
"Mozilla/5.0". The list needs only enough to recognise the phone or the
computer, so the browser and the system are picked out and the rest dropped.
"""

from __future__ import annotations

from django.utils.translation import gettext as _

# First match wins: Edge, Opera and Samsung Internet carry "Chrome/" too, and
# every browser on an iPhone carries "Safari/".
_BROWSERS = (
    ("Edg", "Edge"),
    ("OPR/", "Opera"),
    ("SamsungBrowser/", "Samsung Internet"),
    ("FxiOS/", "Firefox"),
    ("Firefox/", "Firefox"),
    ("CriOS/", "Chrome"),
    ("Chromium/", "Chromium"),
    ("Chrome/", "Chrome"),
    ("Safari/", "Safari"),
)

# iPhone and Android say "like Mac OS X" and "Linux" as well.
_SYSTEMS = (
    ("iPhone", "iPhone"),
    ("iPad", "iPad"),
    ("Android", "Android"),
    ("CrOS", "ChromeOS"),
    ("Windows", "Windows"),
    ("Macintosh", "macOS"),
    ("Linux", "Linux"),
)


def device_name(user_agent: str) -> str:
    """Return "Safari on iPhone" for a User-Agent, or the string itself when unread.

    A string that does not name both a known browser and a known system is
    still the best way to tell its device from the others, so it is kept as sent.
    """
    browser = next((name for token, name in _BROWSERS if token in user_agent), "")
    system = next((name for token, name in _SYSTEMS if token in user_agent), "")
    if browser and system:
        return _("%(browser)s on %(system)s") % {"browser": browser, "system": system}
    return user_agent
