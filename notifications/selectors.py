"""Reading a member's notifications back, grouped, a screenful at a time.

The grouping was decided when each row was written — see
:mod:`notifications.services` — so reading is a count per pile and the few
faces each pile shows, and never a walk through everything a popular post
collected.
"""

from __future__ import annotations

from django.db.models import Count, F, Max, Window
from django.db.models.functions import RowNumber
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, ngettext, pgettext_lazy

from .models import Notification

# How many people a line names before it starts counting the rest. Three is
# what fits beside a sentence on a phone.
FACES = 3

# What the strip above the list offers, and which rows each answer covers. An
# answer and a mention are the same thing to a reader — somebody talking to
# them — and a follow that was returned is still a follow.
FILTERS = (
    {
        # Its own entry rather than the "All" the shelves already carry: what
        # this one stands in front of has a gender in most of the languages
        # that have one, and theirs does not.
        "key": "",
        "label": pgettext_lazy("which notifications are shown", "All"),
        "icon": "bi-bell",
        "kinds": (),
    },
    {
        "key": "replies",
        "label": gettext_lazy("Replies"),
        "icon": "bi-chat",
        "kinds": (Notification.REPLY, Notification.MENTION),
    },
    {
        "key": "likes",
        "label": gettext_lazy("Likes"),
        "icon": "bi-heart",
        "kinds": (Notification.LIKE,),
    },
    {
        "key": "boosts",
        "label": gettext_lazy("Shares"),
        "icon": "bi-repeat",
        "kinds": (Notification.BOOST,),
    },
    {
        "key": "follows",
        "label": gettext_lazy("Follows"),
        "icon": "bi-person-plus",
        "kinds": (Notification.FOLLOW, Notification.ACCEPT),
    },
)

KINDS_BY_FILTER = {entry["key"]: entry["kinds"] for entry in FILTERS}

# The glyph a line is marked with. Chosen here rather than in the template so
# that a kind is named once: the sentence has to be there, because only a
# template can hold a translated plural, but nothing else does.
ICONS = {
    Notification.FOLLOW: "bi-person-plus-fill",
    Notification.ACCEPT: "bi-person-check-fill",
    Notification.LIKE: "bi-heart-fill",
    Notification.BOOST: "bi-repeat",
    Notification.REPLY: "bi-chat-fill",
    Notification.MENTION: "bi-at",
}


def filter_named(key: str) -> str:
    """Return the filter an address asks for, or the one that shows everything."""
    return key if key in KINDS_BY_FILTER else ""


def seen_at(user):
    """Return how far down this member has read, or ``None`` if never."""
    return getattr(getattr(user, "userprofile", None), "notifications_seen_at", None)


def group_stream(user, kinds=()):
    """Return one row per pile, newest first, ready to be paginated.

    ``order_by()`` first because the model has an ordering of its own, and a
    grouped query silently groups by whatever it is ordered on — which would
    put every row in a pile of its own.
    """
    rows = Notification.objects.filter(recipient=user)
    if kinds:
        rows = rows.filter(kind__in=kinds)
    return (
        rows.order_by()
        .values("group_key")
        .annotate(latest=Max("created_at"), total=Count("id"))
        .order_by("-latest", "-group_key")
    )


def unread_count(user) -> int:
    """Return how many piles hold something this member has not read.

    Piles and not rows, so the number on the badge is the number of lines the
    page will actually show them.
    """
    if not getattr(user, "is_authenticated", False):
        return 0
    rows = Notification.objects.filter(recipient=user)
    marker = seen_at(user)
    if marker is not None:
        rows = rows.filter(created_at__gt=marker)
    return rows.order_by().values("group_key").distinct().count()


def faces_for(user, keys, limit: int = FACES) -> dict:
    """Return the last few people in each pile, cut to size in the database.

    A post liked four hundred times must not load four hundred rows to draw
    three faces — the same reason ``fedi.selectors.replies_under`` bounds
    itself with a window function rather than in Python.
    """
    keys = [key for key in dict.fromkeys(keys) if key]
    if not keys:
        return {}
    newest = Window(
        RowNumber(),
        partition_by=[F("group_key")],
        order_by=[F("created_at").desc(), F("id").desc()],
    )
    rows = (
        Notification.objects.filter(recipient=user, group_key__in=keys)
        .annotate(rank=newest)
        .filter(rank__lte=limit)
        .order_by("group_key", "-created_at", "-id")
    )
    piles: dict = {}
    for row in rows:
        piles.setdefault(row.group_key, []).append(row)
    return piles


def who_did_it(faces, total: int) -> str:
    """Return the people in a pile as the subject of a sentence.

    Two names and a count past that. Written here rather than in the template
    because how many names a language shows before it gives up counting is a
    question about the language.
    """
    names = [face.actor_name or face.actor_handle for face in faces if face]
    if not names:
        return ""
    if total <= 1:
        return names[0]
    if total == 2 and len(names) >= 2:
        return _("%(first)s and %(second)s") % {"first": names[0], "second": names[1]}
    shown = names[:2]
    others = total - len(shown)
    if others <= 0:
        return ", ".join(shown)
    return ngettext(
        "%(names)s and %(count)s other",
        "%(names)s and %(count)s others",
        others,
    ) % {"names": ", ".join(shown), "count": others}


def lines_for(groups, user, *, marker=None) -> list[dict]:
    """Turn a page of piles into the lines a template draws."""
    piles = faces_for(user, [group["group_key"] for group in groups])
    lines = []
    for group in groups:
        faces = piles.get(group["group_key"], [])
        if not faces:
            continue
        newest = faces[0]
        lines.append(
            {
                "kind": newest.kind,
                "icon": ICONS.get(newest.kind, "bi-bell-fill"),
                "faces": faces,
                "total": group["total"],
                "who": who_did_it(faces, group["total"]),
                "latest": group["latest"],
                "unread": marker is None or group["latest"] > marker,
                "subject_text": newest.subject_text,
                "subject_url": newest.subject_url,
            }
        )
    return lines


# Which switch governs which kind, and what it is called on the panel. The
# order is the order somebody reads them in: what is said to you, then what is
# said about you, then the counting ones — which are the ones off by default.
PUSH_SWITCHES = (
    {"field": "push_on_reply", "label": gettext_lazy("Someone answers my post")},
    {"field": "push_on_mention", "label": gettext_lazy("Someone mentions me")},
    {"field": "push_on_follow", "label": gettext_lazy("Someone follows me")},
    {"field": "push_on_accept", "label": gettext_lazy("Someone accepts my follow request")},
    {"field": "push_on_like", "label": gettext_lazy("Someone likes my post")},
    {"field": "push_on_boost", "label": gettext_lazy("Someone shares my post")},
)

PUSH_SWITCH_FIELDS = tuple(entry["field"] for entry in PUSH_SWITCHES)


def push_panel(user) -> dict:
    """What the Notifications tab of Settings draws."""
    from django.conf import settings as django_settings

    from .models import PushDevice

    profile = getattr(user, "userprofile", None)
    return {
        "push_offered": bool(django_settings.WEBPUSH_ENABLED),
        "push_switches": [
            {**entry, "on": bool(getattr(profile, entry["field"], False))}
            for entry in PUSH_SWITCHES
        ],
        "push_devices": list(PushDevice.objects.filter(user=user)),
    }
