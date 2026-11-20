"""Reading a member's notifications back, grouped, a screenful at a time.

The grouping was decided when each row was written — see
:mod:`notifications.services` — so reading is a count per pile and the few
faces each pile shows, and never a walk through everything a popular post
collected.
"""

from __future__ import annotations

from django.contrib.auth.base_user import AbstractBaseUser
from django.contrib.auth.models import AnonymousUser
from django.db.models import Count, F, Max, Q, Window
from django.db.models.functions import RowNumber
from django.utils.html import format_html
from django.utils.safestring import mark_safe
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy, ngettext, pgettext_lazy

from fedi.cards import build_card
from fedi.list_cards import list_previews
from fedi.models import (
    FediActivity,
    FediDomainBlock,
    FediReply,
    addressed_on,
    blocked_accounts,
    domain_blocks,
    out_of_sight,
)
from fedi.selectors import post_pages
from fedi.services.accounts import removed_notes
from fedi.utils import address_in
from fedi.utils_actor import actor_of
from fedi.utils_remote import local_movie_id, local_movie_id_in
from moviebuff.visibility import readable
from movies.models import Movie
from users.models import NotificationSound

from . import alerts
from .alerts import ALERT_KINDS
from .models import Notification
from .push import kinds_worth_interrupting, sound_url
from .told import TOLD_BY_THE_SERVER, link_label, said_by_the_server

# How many people a line names before it starts counting the rest. Three is
# what fits beside a sentence on a phone.
FACES = 3

SERVER_TAB = "moderators"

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
        "kinds": (Notification.FOLLOW, Notification.REQUEST, Notification.ACCEPT),
    },
    {
        # What the server itself says, which most members are never told
        # anything of: drawn only for whoever it has something for. The key
        # predates the name and stays, since an address is a promise.
        "key": SERVER_TAB,
        "label": gettext_lazy("Server"),
        "icon": "bi-hdd-rack",
        "kinds": (
            Notification.DECISION,
            Notification.OUTCOME,
            Notification.APPEAL,
            Notification.EXPORT,
            *ALERT_KINDS,
        ),
    },
)

KINDS_BY_FILTER = {entry["key"]: entry["kinds"] for entry in FILTERS}

# The glyph a line is marked with. Chosen here rather than in the template so
# that a kind is named once: the sentence has to be there, because only a
# template can hold a translated plural, but nothing else does.
ICONS = {
    Notification.FOLLOW: "bi-person-plus-fill",
    Notification.REQUEST: "bi-person-fill-lock",
    Notification.ACCEPT: "bi-person-check-fill",
    Notification.LIKE: "bi-heart-fill",
    Notification.BOOST: "bi-repeat",
    Notification.REPLY: "bi-chat-fill",
    Notification.MENTION: "bi-at",
    Notification.DECISION: "bi-shield-exclamation",
    Notification.OUTCOME: "bi-flag-fill",
    Notification.APPEAL: "bi-megaphone-fill",
    Notification.EXPORT: "bi-download",
    Notification.UNPLACED: "bi-inbox-fill",
    Notification.ALERT_REPORT: "bi-flag-fill",
    Notification.ALERT_SIGN_UP: "bi-person-plus-fill",
    Notification.ALERT_APPEAL: "bi-chat-left-text-fill",
    Notification.ALERT_HELD: "bi-shield-exclamation",
    Notification.ALERT_JOINED: "bi-person-check-fill",
    Notification.ALERT_HEALTH: "bi-heart-pulse-fill",
    Notification.ALERT_RELEASE: "bi-arrow-up-circle-fill",
}


def filter_named(key: str) -> str:
    """Return the filter an address asks for, or the one that shows everything."""
    return key if key in KINDS_BY_FILTER else ""


def filters_for(user, chosen: str) -> list[dict]:
    """Return the strip of filters as ``user`` is shown it.

    The server's tab only when it holds something for them, or is the one asked
    for: a link to a list that is always empty is a tab nobody needs.
    """
    if chosen == SERVER_TAB or (
        heard_by(user).filter(kind__in=KINDS_BY_FILTER[SERVER_TAB]).exists()
    ):
        return list(FILTERS)
    return [entry for entry in FILTERS if entry["key"] != SERVER_TAB]


def seen_at(user):
    """Return how far down this member has read, or ``None`` if never."""
    return getattr(getattr(user, "userprofile", None), "notifications_seen_at", None)


def heard_by(user):
    """Return what was raised for ``user`` by accounts they still hear from.

    A mute, a block either way or a suspension made after a line was written
    takes it away as surely as one made before, which kept it from being written.
    So does a moderator removing the answer or the mention a line is about.
    """
    rows = Notification.objects.filter(recipient=user)
    actor = actor_of(user)
    if actor is not None:
        rows = rows.exclude(out_of_sight(actor, "actor_id"))
    # By the address itself: a Like or a follow from a stranger leaves no
    # account row behind to read a server's name from.
    suspended = [
        domain
        for domain, severity in domain_blocks().items()
        if severity == FediDomainBlock.Severity.SUSPEND
    ]
    if suspended:
        rows = rows.exclude(addressed_on(suspended, "actor_id"))
    if accounts := blocked_accounts(FediDomainBlock.Severity.SUSPEND):
        rows = rows.exclude(actor_id__in=accounts)
    return rows.exclude(ap_id__in=removed_notes())


def group_stream(user, kinds=()):
    """Return one row per pile, newest first, ready to be paginated.

    ``order_by()`` first because the model has an ordering of its own, and a
    grouped query silently groups by whatever it is ordered on — which would
    put every row in a pile of its own.
    """
    rows = heard_by(user)
    if kinds:
        rows = rows.filter(kind__in=kinds)
    return (
        rows.order_by()
        .values("group_key")
        .annotate(
            latest=Max("created_at"),
            total=Count("id"),
            handled=Count("id", filter=Q(handled_at__isnull=False)),
            # Whom a pile of alerts names: three reports about one account name it once.
            people=Count("actor_handle", distinct=True),
            # Rows opened one by one from a push are read whatever the marker says.
            latest_unread=Max("created_at", filter=Q(read_at__isnull=True)),
        )
        .order_by("-latest", "-group_key")
    )


def unread_count(user) -> int:
    """Return how many piles hold something this member has not read.

    Piles and not rows, so the number on the badge is the number of lines the
    page will actually show them.
    """
    if not getattr(user, "is_authenticated", False):
        return 0
    rows = heard_by(user).filter(read_at__isnull=True)
    marker = seen_at(user)
    if marker is not None:
        rows = rows.filter(created_at__gt=marker)
    return rows.order_by().values("group_key").distinct().count()


def newest_worth_a_sound(user) -> int:
    """Return the newest line a page left in the background should ring for, or 0.

    Read lines are left out, so one read on another device never rings. Zero
    when there is nothing to ring for, or the member hears nothing at all,
    which also spares the query.
    """
    profile = getattr(user, "userprofile", None)
    kinds = kinds_worth_interrupting(profile) if profile and profile.plays_sound else []
    if not kinds:
        return 0
    # An alert somebody else on the staff dealt with is nothing to ring for.
    rows = heard_by(user).filter(kind__in=kinds, handled_at__isnull=True, read_at__isnull=True)
    if profile.notifications_seen_at is not None:
        rows = rows.filter(created_at__gt=profile.notifications_seen_at)
    return rows.aggregate(newest=Max("pk"))["newest"] or 0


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
        heard_by(user)
        .filter(group_key__in=keys)
        .annotate(rank=newest)
        .filter(rank__lte=limit)
        .order_by("group_key", "-created_at", "-id")
    )
    piles: dict = {}
    for row in rows:
        piles.setdefault(row.group_key, []).append(row)
    return piles


def _named(face) -> str:
    """One person in a sentence: their name, and the way to their page.

    Escaped here rather than by the template, because what comes back is
    assembled into a translated sentence and handed over whole. The name is a
    peer's to write, so it goes through ``format_html``; the markup around it
    is this module's own.
    """
    name = face.actor_name or face.actor_handle
    if not name:
        return ""
    if not face.actor_url:
        return format_html("{}", name)
    return format_html('<a class="notif-who" href="{}">{}</a>', face.actor_url, name)


def who_did_it(faces, total: int) -> str:
    """Return the people in a pile as the subject of a sentence.

    Two names and a count past that. Written here rather than in the template
    because how many names a language shows before it gives up counting is a
    question about the language.

    Each name is a link. The page used to reach a profile through the faces
    alone, on the grounds that a sentence naming three people as links reads as
    several things — but a face is a grey disc thirty-two pixels wide when
    somebody has no picture, and nothing said it was a door. The count that
    follows the names is not a link: it stands for people this line does not
    name.

    Safe because every piece of it is: the names go through ``format_html`` and
    the sentences around them are our own catalogue's.
    """
    names = [said for face in faces if face and (said := _named(face))]
    if not names:
        return ""
    if total <= 1:
        return mark_safe(names[0])
    if total == 2 and len(names) >= 2:
        return mark_safe(_("%(first)s and %(second)s") % {"first": names[0], "second": names[1]})
    shown = names[:2]
    others = total - len(shown)
    if others <= 0:
        return mark_safe(", ".join(shown))
    return mark_safe(
        ngettext(
            "%(names)s and %(count)s other",
            "%(names)s and %(count)s others",
            others,
        )
        % {"names": ", ".join(shown), "count": others}
    )


# What a line can show of the thing it is about, and nothing it cannot: a
# follow is about a person, and a mention is about a peer's post, which a line
# shows only in its words.
NO_PREVIEW: dict = {
    "poster": "",
    "title": "",
    "year": None,
    "href": "",
    "words": "",
    "on_answer": False,
}


def _answers(rows) -> dict[str, tuple[str, int]]:
    """Return the answers a page of notifications names: the post each hangs from, and its row.

    A like names the post outright, or an answer of the reader's, which is not a
    post — so the post it hangs from is one more lookup away, and the line has
    to say it was the answer. An answer's own line names the answer it brought
    too, to open the page right at it. All of it read for the whole page at once.
    """
    wanted = {row.object_id for row in rows if row.object_id} | {
        row.subject_url for row in rows if row.kind == Notification.REPLY and row.subject_url
    }
    if not wanted:
        return {}
    return {
        ap_id: (parent_note_id, pk)
        for ap_id, parent_note_id, pk in FediReply.objects.filter(
            ap_id__in=wanted, deleted_at__isnull=True
        ).values_list("ap_id", "parent_note_id", "id")
    }


def _posts(note_ids, *, reader: AbstractBaseUser | AnonymousUser | None) -> dict[str, dict]:
    """Return the note behind each address, for the posts we hold that ``reader`` may read.

    Only ours. A mention is about a peer's post, and the line shows only its
    words; it opens on the post's page here when the post is held.

    Read under the rule :func:`fedi.selectors.posts_held` applies to our posts:
    an answer's line is drawn from the post its thread hangs from, which is
    somebody else's, and whoever stopped following them, or was removed as
    their follower, or stands across a block from them, is shown the line's
    words and nothing of that post; so is everybody, once its author is suspended.
    """
    note_ids = {note_id for note_id in note_ids if note_id}
    if not note_ids:
        return {}
    ours = FediActivity.objects.filter(
        readable(reader, owner="actor__user"),
        object_id__in=note_ids,
        type__in=("Create", "Update"),
        deleted_at__isnull=True,
    )
    if (actor := actor_of(reader)) is not None:
        ours = ours.exclude(out_of_sight(actor, "actor__actor_id", muted_too=False))
    if suspended := blocked_accounts(FediDomainBlock.Severity.SUSPEND):
        ours = ours.exclude(actor__actor_id__in=suspended)
    held = {}
    for row in ours.order_by("created_at").values("object_id", "payload"):
        obj = (row["payload"] or {}).get("object")
        if isinstance(obj, dict):
            held[row["object_id"]] = obj
    return held


def _movies(objs) -> dict[int, Movie]:
    """Return the movie each note is about, for the whole page in one query."""
    wanted = {}
    for note_id, obj in objs.items():
        movie_id = local_movie_id_in(obj.get("content")) or local_movie_id(obj.get("url"))
        if movie_id:
            wanted[note_id] = movie_id
    if not wanted:
        return {}
    rows = {movie.id: movie for movie in Movie.objects.filter(id__in=set(wanted.values()))}
    return {note_id: rows[mid] for note_id, mid in wanted.items() if mid in rows}


def previews_for(rows, reader: AbstractBaseUser | AnonymousUser | None) -> dict[int, dict]:
    """Return what each pile is about — the poster, the title, and where it leads.

    A page that said "Asulf517 liked your post" and stopped there was asking the
    reader which post, of the four hundred they have written. The answer is on
    the post itself, so this goes and gets it: the same card the feed draws,
    cut down to the three things that identify a film, or a list, at a glance.

    Everything is read for the whole page at once — the posts, the movies under
    them, and the pages they are opened on — because a screenful is thirty
    lines and this used to be nothing at all.

    Only what ``reader`` may still read is drawn (see :func:`_posts`). A like
    or a boost is on their own post, which they may always read.
    """
    answers = _answers(rows)
    about = {
        row.pk: answers.get(row.object_id, (row.object_id, None))[0]
        for row in rows
        if row.object_id
    }
    objs = _posts(about.values(), reader=reader)
    movies = _movies(objs)
    lists = list_previews((("", obj) for obj in objs.values()), reaches_out=False)
    # Ours, and the peers' posts a mention names: one lookup for both.
    pages = post_pages(
        [
            *objs,
            *(
                address_in(row.object_id)
                for row in rows
                if row.kind == Notification.MENTION and row.object_id
            ),
        ]
    )
    previews = {}
    for row in rows:
        note_id = about.get(row.pk, "")
        obj = objs.get(note_id)
        # What was done to an answer of the reader's, rather than to a post.
        answer = answers.get(row.object_id)
        # An answer and a mention carry the words that were written, and so does
        # whatever was done to an answer; a like and a boost of a post carry the
        # title of what they were put on, which the card says better.
        words = (
            row.subject_text
            if answer or row.kind in (Notification.REPLY, Notification.MENTION)
            else ""
        )
        if obj is None:
            previews[row.pk] = {
                **NO_PREVIEW,
                "words": words,
                # Here rather than at its origin, where a note kept to the few it
                # names shows to nobody who is not signed in there.
                "href": (
                    pages.get(address_in(row.object_id)) if row.kind == Notification.MENTION else ""
                )
                or row.subject_url,
                "on_answer": answer is not None,
            }
            continue
        card = build_card(obj, movie=movies.get(note_id), list_preview=lists.get(("", note_id)))
        # The post, not the film: the reader is being told about something
        # that happened to what they wrote, and that is the page it happened
        # on — at the answer itself, further down, when it was about one.
        shown = answers.get(row.subject_url) if row.kind == Notification.REPLY else answer
        page = pages.get(note_id, "")
        previews[row.pk] = {
            "poster": card["poster"],
            "title": card["title"],
            "year": card["year"],
            "href": f"{page}#reply-{shown[1]}" if page and shown else page,
            "words": words,
            "on_answer": answer is not None,
        }
    return previews


def lines_for(groups, user, *, marker=None) -> list[dict]:
    """Turn a page of piles into the lines a template draws.

    ``first_seen`` marks the first line the reader had already read, so the
    page can rule off where they left it — drawn only when something above it
    is new, since a rule at the top of a list divides nothing.
    """
    piles = faces_for(user, [group["group_key"] for group in groups])
    newest_rows = [
        pile[0]
        for pile in piles.values()
        if pile and pile[0].kind not in (*TOLD_BY_THE_SERVER, *ALERT_KINDS)
    ]
    previews = previews_for(newest_rows, user)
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
                "actor_id": newest.actor_id,
                "actor_handle": newest.actor_handle,
                "total": group["total"],
                "who": who_did_it(faces, group["total"]),
                "latest": group["latest"],
                "unread": (unread := group["latest_unread"]) is not None
                and (marker is None or unread > marker),
                "preview": previews.get(newest.pk, dict(NO_PREVIEW)),
                "subject_text": newest.subject_text,
                "subject_url": newest.subject_url,
                "said": (said := said_by_the_server(newest.kind, newest.subject_text)),
                # The server speaking has no face to show.
                "show_faces": not said,
                "said_link": link_label(newest.kind) if newest.subject_url else "",
            }
        )
        if newest.kind in ALERT_KINDS:
            lines[-1].update(_alert_line(newest, faces, group, reader=user))
    seen = [line for line in lines if not line["unread"]]
    if seen and seen[0] is not lines[0]:
        seen[0]["first_seen"] = True
    return lines


def _alert_line(newest, faces, group, *, reader) -> dict:
    """What an alert's line says beyond a line's usual pieces, and where it leads.

    Its sentence is its own, since nobody did anything to the reader; its face
    is drawn only when it names somebody; its link opens the administration;
    and it says when somebody on the staff has already dealt with it.
    """
    total = group["total"]
    named, seen = [], set()
    for face in faces:
        if (whom := face.actor_handle or face.actor_name) not in seen:
            seen.add(whom)
            named.append(face)
    who = who_did_it(named, group.get("people") or len(named))
    return {
        "alert": True,
        "badge": alerts.badge(newest.kind, newest.subject_text),
        "faces": named,
        "said": alerts.sentence(newest.kind, who, total, newest.subject_text),
        "show_faces": bool(newest.actor_name or newest.actor_handle),
        "subject_url": alerts.where_it_leads(newest.kind, newest.subject_url, total),
        "said_link": str(alerts.LINK_LABEL),
        "handled": alerts.handled_note(
            by_id=newest.handled_by_id,
            by_label=newest.handled_by_label,
            handled=group.get("handled", 0),
            total=total,
            reader_id=getattr(reader, "pk", None),
        ),
    }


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
    {"field": "push_on_moderation", "label": gettext_lazy("What the moderators tell me")},
    {"field": "push_on_unplaced", "label": gettext_lazy("My media server sent titles to sort")},
)

PUSH_SWITCH_FIELDS = tuple(entry["field"] for entry in PUSH_SWITCHES)


def push_panel(user) -> dict:
    """What the Notifications tab of Settings draws."""
    from django.conf import settings as django_settings

    from .models import PushDevice

    profile = getattr(user, "userprofile", None)
    return {
        # Every alert's switch: the page shows only those the member's role
        # may receive, which only the moderation app can say (``ALERTS``).
        "alert_switches": [
            {
                **entry,
                "on": bool(getattr(profile, entry["field"], False)),
                "value": getattr(profile, entry["field"], None),
            }
            for entry in alerts.SWITCHES
        ],
        "push_offered": bool(django_settings.WEBPUSH_ENABLED),
        "push_switches": [
            {**entry, "on": bool(getattr(profile, entry["field"], False))}
            for entry in PUSH_SWITCHES
        ],
        "push_devices": list(PushDevice.objects.filter(user=user)),
        "plays_sound": bool(getattr(profile, "plays_sound", True)),
        "sounds": [
            {
                "value": value,
                "label": label,
                "src": sound_url(value),
                "on": value == getattr(profile, "notification_sound", NotificationSound.DING),
            }
            for value, label in NotificationSound.choices
        ],
    }
