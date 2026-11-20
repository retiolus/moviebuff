"""Strangers' mentions screened for spam: held for the moderators, then released or rejected.

A note from an account nobody here follows, naming or answering members here,
is held when it names many of them at once, carries a word the moderators
listed, or comes with a link from an account this server had never seen before
the last day or so. Held, it is nothing yet: not stored, not told to anyone,
not shown. A moderator either lets it through, and it is taken in as the inbox
would have taken it, or drops it.

The screening is asked by the inbox task (``fedi.tasks.process_inbox_activity``)
once the delivery's signature is verified, and the verified actor document is
kept with the held row: releasing it is taking it in later, and there is
nothing to verify again by then — a signature carries a ``Date`` its own
server's peers stop accepting within hours.
"""

from __future__ import annotations

import re
from datetime import timedelta
from html import unescape
from html.parser import HTMLParser
from urllib.parse import urlsplit

from django.db import transaction
from django.dispatch import Signal
from django.utils import timezone

from fedi.models import (
    NOTE_ID_MAX,
    FediActor,
    FediFollowing,
    FediInboxActivity,
    FediRemoteActor,
    FediReply,
    FediSpamSettings,
    server_of,
)
from fedi.services.mentions import mentioned_in, speaks_to
from fedi.services.replies import answers_here
from fedi.utils import actor_spellings, address_in
from fedi.utils_remote import is_local_iri
from moviebuff.logs import log_evt

MENTIONS = "mentions"
KEYWORD = "keyword"
NEW_ACCOUNT = "new_account"

# Sent with the held row as ``held`` each time a delivery is kept back.
mention_held = Signal()

# Text that is a web address whether or not the sender's server made a link of it.
_BARE_LINK = re.compile(r"\b(?:https?://|www\.)\S", re.IGNORECASE)
# Tags a reader sees as a break between words, though no character stands there.
_BREAKS = {"br", "p", "div", "li", "blockquote", "pre", "h1", "h2", "h3", "h4", "h5", "h6"}
# Characters drawn as nothing, which would otherwise split a listed word unseen.
_INVISIBLE = dict.fromkeys(map(ord, "­​‌‍⁠﻿"))
# More mentions than this are not looked up: a note naming that many is held anyway.
_MENTIONS_READ = 50


def spam_settings() -> FediSpamSettings:
    """The moderators' settings, or the defaults when they never saved any."""
    return FediSpamSettings.objects.filter(pk=1).first() or FediSpamSettings(pk=1)


def _storable(text: str) -> str:
    """``text`` without what PostgreSQL cannot hold in a string and JSON can still carry."""
    return text.replace("\x00", "").encode("utf-8", "replace").decode("utf-8")


def held_address(value) -> str:
    """An address as a held row keeps its note and its sender: one spelling, cut to fit."""
    return _storable(address_in(value))[:NOTE_ID_MAX]


def released(rec: FediInboxActivity) -> bool:
    """Whether a moderator let this delivery through and it is still to be taken in."""
    return rec.status == FediInboxActivity.RECEIVED and bool(rec.held_reasons)


def rows_of_the_note(sender: str, note_id: str, statuses: list[str], **narrower):
    """The kept-back deliveries ``sender`` made of the note at ``note_id``, oldest first.

    A note goes to one row per member it reaches, and its edits after it; they
    are matched on the sender the signature named and the note the body named,
    as :func:`hold` wrote them down.
    """
    sender, note_id = held_address(sender), held_address(note_id)
    if not sender or not note_id:
        return FediInboxActivity.objects.none()
    return (
        FediInboxActivity.objects.filter(
            held_sender=sender, held_note_id=note_id, status__in=statuses, **narrower
        )
        .exclude(held_reasons=[])
        .order_by("created_at", "pk")
    )


def kept_back(author: str, note_id: str) -> bool:
    """Whether a moderator holds, or turned away, what ``author`` wrote at ``note_id``.

    Read wherever else a note could come in by: fetched along a thread, a held
    note would be stored before anybody decided, and a rejected one after.
    """
    return rows_of_the_note(
        author, note_id, [FediInboxActivity.HELD, FediInboxActivity.REJECTED]
    ).exists()


def _reasons_already_given(sender: str, note_id: str) -> list[str]:
    """Why the note an edit is about is already held, or nothing when it is not.

    An edit of a held note is held with it, whatever it says now: let through on
    its own, it would be the note, stored and told, with nobody having read it.
    Every row of a held note carries the reasons its first one was held for, so
    one row says them all.
    """
    # Any one row, unordered: ordering them would read every row of a wave.
    reasons = next(
        iter(
            rows_of_the_note(sender, note_id, [FediInboxActivity.HELD])
            .order_by()
            .values_list("held_reasons", flat=True)[:1]
        ),
        None,
    )
    return sorted({code for code in reasons or [] if isinstance(code, str)})


def _followed(sender: str) -> bool:
    return FediFollowing.objects.filter(
        remote_actor_id__in=actor_spellings(sender), state=FediFollowing.ACCEPTED
    ).exists()


def _members_named(obj: dict) -> int:
    """How many accounts of this server a note names in its ``Mention`` tags."""
    named = {
        spelling
        for href in mentioned_in(obj)
        if is_local_iri(href)
        for spelling in actor_spellings(href)
    }
    return FediActor.objects.filter(actor_id__in=named).count() if named else 0


def _markup_of(obj: dict) -> str:
    """Everything a note says, as the markup it came in."""
    parts = [obj.get(field) for field in ("name", "summary", "content")]
    content_map = obj.get("contentMap")
    if isinstance(content_map, dict):
        parts += content_map.values()
    return "\n".join(part for part in parts if isinstance(part, str))


class _Reading(HTMLParser):
    """What a note's markup shows a reader, and every address its links go to."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.pieces: list[str] = []
        self.hrefs: list[str] = []
        self.depth = 0
        self.bare_link = False

    def handle_starttag(self, tag, attrs):
        if tag in _BREAKS:
            self.pieces.append(" ")
        if tag != "a":
            return
        self.depth += 1
        href = dict(attrs).get("href")
        if isinstance(href, str) and href.strip():
            self.hrefs.append(href.strip())

    def handle_endtag(self, tag):
        if tag in _BREAKS:
            self.pieces.append(" ")
        if tag == "a" and self.depth:
            self.depth -= 1

    def handle_data(self, data):
        self.pieces.append(data)
        # Inside a link, it is the address the link goes to that counts.
        if not self.depth and _BARE_LINK.search(data):
            self.bare_link = True


def _read(markup: str) -> _Reading:
    reading = _Reading()
    reading.feed(markup)
    reading.close()
    return reading


def _plain(text: str) -> str:
    return " ".join(_storable(unescape(text)).translate(_INVISIBLE).split())


def visible_text(markup) -> str:
    """The words a piece of a note's markup shows, as one line: no tag, no entity."""
    return _plain("".join(_read(markup).pieces)) if isinstance(markup, str) else ""


def quoted_text(markup) -> str:
    """The words a piece of a note's markup shows a reader, as one line, to quote it.

    Each entity is read once, as a browser would: ``&amp;lt;`` is the text ``&lt;``.
    :func:`visible_text` reads them twice, so that spam cannot hide a word that way.
    """
    if not isinstance(markup, str):
        return ""
    return " ".join(_storable("".join(_read(markup).pieces)).split())


def _host_of(address: str) -> str:
    try:
        return (urlsplit(address).hostname or "").lower()
    except ValueError:
        return ""


def _tags_of(obj: dict, kind: str) -> list[dict]:
    tags = obj.get("tag")
    tags = [tags] if isinstance(tags, dict) else tags if isinstance(tags, list) else []
    named = [tag for tag in tags if isinstance(tag, dict) and tag.get("type") == kind]
    return named[:_MENTIONS_READ]


def _profile_of(mention: dict) -> tuple[str, str]:
    """The server a ``Mention`` names and the ``https://server/@name`` page Mastodon links to."""
    href, name = mention.get("href"), mention.get("name")
    if not isinstance(href, str) or not isinstance(name, str):
        return "", ""
    host = _host_of(href)
    if is_local_iri(href):
        return "", ""
    user, _, named_host = name.removeprefix("@").partition("@")
    if not host or not user or (named_host and named_host.lower() != host):
        return "", ""
    return host, address_in(f"https://{host}/@{user}")


def _not_out(obj: dict, sender: str) -> set[str]:
    """The links a note may carry that lead to nothing but the Fediverse itself.

    An account it mentions, by its address or its profile page, and a hashtag
    page of the sender's own server. A ``Mention`` tag is the sender's to write,
    so one naming a shop's page must not let a link to it pass: an account must
    be known here, or its profile sit on a server this one already knows; a tag
    page must be the sender's own server's, which says nothing a link to their
    profile would not.
    """
    hrefs = [
        href for href in mentioned_in(obj) if isinstance(href, str) and not is_local_iri(href)
    ][:_MENTIONS_READ]
    spellings = {spelling for href in hrefs for spelling in actor_spellings(href)}
    allowed: set[str] = set()
    if spellings:
        known = FediRemoteActor.objects.filter(id__in=spellings).values_list("id", "profile_url")
        allowed |= {address_in(address) for row in known for address in row}
    profiles = dict(_profile_of(mention) for mention in _tags_of(obj, "Mention"))
    profiles.pop("", None)
    if profiles:
        servers = (
            FediRemoteActor.objects.filter(host__in=profiles)
            .order_by()
            .values_list("host", flat=True)
            .distinct()
        )
        allowed |= {profiles[host] for host in set(servers)}
    own = _host_of(sender)
    if own:
        allowed |= {
            address_in(tag.get("href"))
            for tag in _tags_of(obj, "Hashtag")
            if _host_of(address_in(tag.get("href"))) == own
        }
    return allowed - {""}


def _leads_out(href: str, accounts: set[str]) -> bool:
    try:
        scheme = urlsplit(href).scheme.lower()
    except ValueError:
        # Nothing can say where it goes, so nothing says it stays here.
        return True
    if scheme not in ("http", "https") or is_local_iri(href):
        return False
    return address_in(href) not in accounts


def _links_of(obj: dict, sender: str) -> tuple[list[str], bool]:
    """The addresses a note's links lead to off this server, and whether it writes one out bare.

    A link's class makes it neither a mention nor a hashtag: it is the sender's
    to write. What does not count is said by :func:`_not_out`.
    """
    reading = _read(_markup_of(obj))
    outward = [href for href in reading.hrefs if _leads_out(href, set())]
    if outward:
        allowed = _not_out(obj, sender)
        outward = [href for href in outward if _leads_out(href, allowed)]
    return list(dict.fromkeys(outward)), reading.bare_link


def links_out(obj: dict, sender: str) -> list[str]:
    """The addresses a note by ``sender`` links to off this server, in order, once each."""
    return _links_of(obj, sender)[0] if isinstance(obj, dict) else []


def carries_a_link(obj: dict, sender: str) -> bool:
    """Whether a note links out, or writes out an address a reader could follow."""
    outward, bare = _links_of(obj, sender)
    return bool(outward) or bare


def _listed_word(obj: dict, keywords: str, sender: str) -> bool:
    """Whether a note shows a listed word, or links to an address holding one.

    Matched on what the note shows, never on its markup: a word split by a tag
    or an entity is still read as the word, and a word only the markup holds
    (a class, a ``rel``) is never read at all. The addresses its links lead out
    to are looked in too, apart, so that a listed domain holds a link to it.
    """
    words = {word for line in keywords.splitlines() if (word := _plain(line).casefold())}
    if not words:
        return False
    shown = visible_text(_markup_of(obj)).casefold()
    addresses = [_plain(href).casefold() for href in links_out(obj, sender)]
    return any(word in shown or any(word in href for href in addresses) for word in words)


def _new_here(sender: str, hours: int) -> bool:
    """Whether this server had never seen ``sender`` before the last ``hours``.

    Seen means known as an account, or answering something here: either older
    than the window makes it a known face. Both are read through an index, as
    every delivery of a wave asks it again.
    """
    before = timezone.now() - timedelta(hours=hours)
    spellings = actor_spellings(sender)
    if FediRemoteActor.objects.filter(id__in=spellings, created_at__lt=before).exists():
        return False
    server = server_of(sender)
    return not (
        server
        and FediReply.objects.filter(
            author_server=server, author_actor_id__in=spellings, created_at__lt=before
        ).exists()
    )


def held_for(activity: dict, obj: dict, *, recipient: str, sender: str) -> list[str]:
    """Why a note delivered to ``recipient`` is held, or nothing when it goes through.

    Only a note that names or answers members here is screened, and only from an
    account nobody here follows: following somebody is reading what they send.
    """
    if not isinstance(obj, dict) or not sender:
        return []
    already = _reasons_already_given(sender, obj.get("id"))
    if already:
        return already
    screen = spam_settings()
    if not screen.enabled or _followed(sender):
        return []
    if not (speaks_to(activity, obj, recipient) or answers_here(obj)):
        return []
    reasons = []
    if _members_named(obj) >= screen.min_mentions:
        reasons.append(MENTIONS)
    if screen.keywords.strip() and _listed_word(obj, screen.keywords, sender):
        reasons.append(KEYWORD)
    if carries_a_link(obj, sender) and _new_here(sender, screen.new_account_hours):
        reasons.append(NEW_ACCOUNT)
    return reasons


def hold(rec: FediInboxActivity, reasons: list[str], signed_actor: dict, note_id) -> None:
    """Keep a verified delivery back for the moderators, with what releasing it needs.

    Says so through :data:`mention_held`, for the staff to be told by an app
    this one does not know.
    """
    signed_actor = signed_actor if isinstance(signed_actor, dict) else {}
    rec.status = FediInboxActivity.HELD
    rec.held_reasons = list(reasons)
    rec.held_actor = signed_actor
    rec.held_note_id = held_address(note_id)
    rec.held_sender = held_address(signed_actor.get("id"))
    rec.last_error = ""
    rec.save(
        update_fields=[
            "status",
            "held_reasons",
            "held_actor",
            "held_note_id",
            "held_sender",
            "last_error",
            "updated_at",
        ]
    )
    mention_held.send(sender=FediInboxActivity, held=rec)


def drop_held(sender: str, note_id: str) -> int:
    """Forget what is kept back of a note its author deleted. Returns how many rows went.

    A note let through and not yet taken in goes too: taken in after the
    ``Delete``, it would come back.
    """
    removed, _ = rows_of_the_note(
        sender, note_id, [FediInboxActivity.HELD, FediInboxActivity.RECEIVED]
    ).delete()
    if removed:
        log_evt("inbox.held.withdrawn", remote_actor_id=sender, object_id=note_id, rows=removed)
    return removed


def _queue_take(rec_id: int) -> None:
    from fedi.tasks import _queue, take_released

    _queue(take_released, rec_id)


def _decide(rec: FediInboxActivity, status: str) -> bool:
    with transaction.atomic():
        row = (
            FediInboxActivity.objects.select_for_update()
            .filter(pk=rec.pk, status=FediInboxActivity.HELD)
            .first()
        )
        if row is None:
            return False
        row.status = status
        row.save(update_fields=["status", "updated_at"])
        if status == FediInboxActivity.RECEIVED:
            transaction.on_commit(lambda: _queue_take(row.pk))
    rec.status = status
    return True


def release_held(rec: FediInboxActivity) -> bool:
    """Let a held delivery through, as if it had never been held. Returns whether it was held.

    The row goes back to ``received`` and is taken in out of band, on the
    worker, by the same path the inbox runs: the note is stored, or told to
    whoever it names, exactly as it would have been. Another moderator's
    release, or rejection, of the same row in the meantime makes this one do
    nothing.
    """
    let_through = _decide(rec, FediInboxActivity.RECEIVED)
    if let_through:
        log_evt("inbox.held.released", inbox_activity_id=rec.pk)
    return let_through


def reject_held(rec: FediInboxActivity) -> bool:
    """Drop a held delivery for good. Returns whether it was held.

    The row stays, ``rejected``, until it is as old as the moderators keep
    them (:func:`forget_old_held`), so that what was turned away can still be
    looked at; nothing of it is ever taken in.
    """
    dropped = _decide(rec, FediInboxActivity.REJECTED)
    if dropped:
        log_evt("inbox.held.rejected", inbox_activity_id=rec.pk)
    return dropped


def forget_old_held() -> int:
    """Delete held and rejected deliveries older than the moderators keep them. Returns how many."""
    before = timezone.now() - timedelta(days=spam_settings().kept_days)
    removed, _ = FediInboxActivity.objects.filter(
        status__in=[FediInboxActivity.HELD, FediInboxActivity.REJECTED], created_at__lt=before
    ).delete()
    if removed:
        log_evt("inbox.held.forgotten", rows=removed)
    return removed
