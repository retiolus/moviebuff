"""What is worth interrupting a member for, what a device is shown, and in whose language.

A worker has no request, so it has no language either. The words are rendered
here under the reader's own — see ``connections.tasks._written_for``, which
settled the same problem for a sentence written onto a row.

The sentences are the ones the page already says, character for character. That
is not tidiness: it means a push and the line it stands for read the same, and
that the catalogue gains nothing new to translate.
"""

from __future__ import annotations

import json
from urllib.parse import urlparse

from django.conf import settings
from django.templatetags.static import static
from django.urls import reverse
from django.utils import translation
from django.utils.translation import ngettext

from connectors import webpush
from fedi.models import FediReply
from fedi.selectors import post_pages
from fedi.utils import absolute_url, address_in
from users.models import NotificationSound, language_of

from .alerts import ALERT_KINDS, switched_on
from .alerts import SWITCH_FOR as ALERT_SWITCH_FOR
from .alerts import badge as alert_badge
from .alerts import sentence as alert_sentence
from .alerts import wants as alerts_wanted
from .models import Notification
from .told import TOLD_BY_THE_SERVER, said_by_the_server

# Singular and plural exactly as ``notifications/partials/line.html`` writes
# them. A push is about one thing that one person did, so the singular is what
# is ever asked for — but the pair is what gettext is keyed on.
SENTENCES = {
    Notification.FOLLOW: ("%(who)s followed you.", "%(who)s followed you."),
    Notification.REQUEST: ("%(who)s asked to follow you.", "%(who)s asked to follow you."),
    Notification.ACCEPT: (
        "%(who)s accepted your follow request.",
        "%(who)s accepted your follow requests.",
    ),
    Notification.LIKE: ("%(who)s liked your post.", "%(who)s liked your post."),
    Notification.BOOST: ("%(who)s shared your post.", "%(who)s shared your post."),
    Notification.REPLY: ("%(who)s answered your post.", "%(who)s answered your post."),
    Notification.MENTION: ("%(who)s mentioned you.", "%(who)s mentioned you."),
}
# The same three, when what was liked, shared or answered is one of the
# member's answers rather than a post of theirs.
SENTENCES_ON_AN_ANSWER = {
    Notification.LIKE: ("%(who)s liked your reply.", "%(who)s liked your reply."),
    Notification.BOOST: ("%(who)s shared your reply.", "%(who)s shared your reply."),
    Notification.REPLY: ("%(who)s answered your reply.", "%(who)s answered your reply."),
}


# Which switch on the profile governs which kind. Written out rather than
# derived from the name, because a typo in a name that is derived is a kind
# that silently stops pushing and nothing says so.
SWITCH_FOR = {
    Notification.FOLLOW: "push_on_follow",
    # Somebody asking is somebody following, held at the door.
    Notification.REQUEST: "push_on_follow",
    Notification.ACCEPT: "push_on_accept",
    Notification.LIKE: "push_on_like",
    Notification.BOOST: "push_on_boost",
    Notification.REPLY: "push_on_reply",
    Notification.MENTION: "push_on_mention",
    # One switch for everything the server says about the member's account.
    Notification.DECISION: "push_on_moderation",
    Notification.OUTCOME: "push_on_moderation",
    Notification.APPEAL: "push_on_moderation",
    Notification.EXPORT: "push_on_moderation",
    Notification.UNPLACED: "push_on_unplaced",
    # An alert's switch decides whether it is written at all, so it decides
    # whether it is pushed too.
    **ALERT_SWITCH_FOR,
}


def kinds_worth_interrupting(profile) -> list[str]:
    """Return the kinds this member switched on, which both push and ring."""
    return [
        kind
        for kind, switch in SWITCH_FOR.items()
        if (switched_on(profile, kind) if kind in ALERT_KINDS else getattr(profile, switch, False))
    ]


def sound_url(name: str) -> str:
    """Return where one of the sounds is served, the first one for a name that is none."""
    if name not in NotificationSound.values:
        name = NotificationSound.DING
    # MP3, the one format every browser plays: Safari has no Ogg Vorbis.
    return static(f"notifications/sounds/{name}.mp3")


def wanted(row: Notification) -> bool:
    """Say whether this member asked to be interrupted for this kind of thing."""
    switch = SWITCH_FOR.get(row.kind)
    # Answered before the member is looked at: a kind nothing maps to is one
    # nobody has a switch for, and reading a switch that does not exist off a
    # profile is how a new kind would quietly start pushing to everybody.
    if switch is None:
        return False
    profile = getattr(row.recipient, "userprofile", None)
    if profile is not None and row.kind in ALERT_KINDS:
        return alerts_wanted(profile, row.kind, row.subject_text)
    return bool(profile and getattr(profile, switch, False))


def push_contact() -> str:
    """Return the address a push service is given to reach whoever runs this server.

    The operator's own when the library accepts it, the server's address
    otherwise: a contact it refuses fails every message, and says so only in
    the worker's log.
    """
    given = settings.WEBPUSH_CONTACT
    if given and webpush.accepts_contact(given):
        return given
    return settings.ACTIVITYPUB_DOMAIN


def sentence_for(row: Notification) -> str:
    """Return what happened, in one line, in the language it will be read in."""
    if row.kind in TOLD_BY_THE_SERVER:
        return said_by_the_server(row.kind, row.subject_text)
    if row.kind in ALERT_KINDS:
        return str(
            alert_sentence(row.kind, row.actor_name or row.actor_handle, 1, row.subject_text)
        )
    one, many = SENTENCES.get(row.kind, SENTENCES[Notification.MENTION])
    if (
        row.kind in SENTENCES_ON_AN_ANSWER
        and FediReply.objects.filter(ap_id=row.object_id, deleted_at__isnull=True).exists()
    ):
        one, many = SENTENCES_ON_AN_ANSWER[row.kind]
    return ngettext(one, many, 1) % {"who": row.actor_name or row.actor_handle}


def where_it_leads(row: Notification) -> str:
    """Return the address a notification is about: the thing itself, or the list."""
    if row.kind == Notification.REQUEST:
        # Where it can be answered; the requester's profile has no say in it.
        return absolute_url(reverse("follow_requests", args=[row.recipient.username]))
    where = row.subject_url or reverse("notifications")
    if row.kind == Notification.MENTION and row.object_id:
        # Opened here when held here, as the page's line is: see previews_for.
        address = address_in(row.object_id)
        where = (post_pages([address]).get(address) if address else "") or where
    # A post's or an account's address is kept whole; only a path is this server's.
    return where if urlparse(where).scheme else absolute_url(where)


def payload_for(row: Notification) -> str:
    """Return the JSON one device is handed, small enough for a push service.

    Every service caps a body — four kilobytes is the usual figure — and both
    of the strings below are already cut to the width of their column, so this
    is nowhere near it.
    """
    with translation.override(language_of(row.recipient)):
        body = {
            "title": sentence_for(row),
            # What these rows keep there is a code for the title, not words.
            "body": (
                alert_badge(row.kind, row.subject_text)
                if row.kind in ALERT_KINDS
                else ""
                if row.kind in TOLD_BY_THE_SERVER
                else row.subject_text
            ),
            # Through this server first, so that opening it marks it read;
            # absolute, because a service worker opens a window and a window
            # needs a whole address.
            "url": absolute_url(reverse("open_notification", args=[row.pk])),
            # One notification per event, which is what was asked for: the tag
            # is the row's own id, so nothing collapses into anything else —
            # and a delivery retried after a timeout replaces its own attempt
            # rather than showing twice.
            "tag": f"notification-{row.pk}",
        }
    return json.dumps(body)
