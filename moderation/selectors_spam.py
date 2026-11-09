"""What the held-mentions page reads: the notes kept back, who sent them, and why."""

import json
from functools import reduce
from operator import or_
from urllib.parse import urlsplit

from django.db.models import Case, CharField, Count, F, Min, Q, Value, When
from django.db.models.functions import MD5, Cast, Concat
from django.utils.translation import gettext_lazy as _

from fedi.models import FediInboxActivity
from fedi.services.accounts import bare
from fedi.services.spam import held_address, links_out, visible_text
from fedi.utils import actor_spellings

REASON_WORDS = {
    "mentions": _("mentions many members here"),
    "keyword": _("contains a listed word"),
    "new_account": _("an account new here, with a link"),
}
TEXT_MOST = 400
LINKS_MOST = 5
# A delivery of one note to several members is one row each, and so is each of
# its edits: what they share is who sent them and the note they are about, as
# the inbox wrote both down when it held them. Never the body, which is whatever
# the sender wrote. A row held before those were written down is its own group.
NOTE_KEY = Case(
    When(held_note_id="", then=Concat(Value("#"), Cast("pk", CharField()))),
    default=F("held_note_id"),
    output_field=CharField(),
)
# Longer than any key a page hands out: anything else is not a row's number.
_KEY_DIGITS = 18


def _held():
    return FediInboxActivity.objects.filter(status=FediInboxActivity.HELD)


def _notes(rows):
    return rows.annotate(note=NOTE_KEY).values("held_sender", "note")


def held_note_count() -> int:
    """How many notes are held, a note delivered to several members counting once."""
    return _notes(_held()).distinct().count()


def held_note_queue():
    """The held notes, oldest first so whoever waited longest is read first.

    Rows are ``{"key", "first"}``, the key being one of the note's rows, which
    :func:`held_groups` reads the rest of the note from.
    """
    return _notes(_held()).annotate(key=Min("pk"), first=Min("created_at")).order_by("first", "key")


def held_notes_from(addresses) -> list[str]:
    """The keys of the held notes sent by any of the accounts at ``addresses``."""
    senders = {held_address(address) for address in addresses} - {""}
    spellings = {spelling for address in addresses for spelling in actor_spellings(address)}
    if not senders and not spellings:
        return []
    rows = _held().filter(
        Q(held_sender__in=senders) | Q(held_sender="", held_actor__id__in=spellings)
    )
    return [str(key) for key in _notes(rows).annotate(key=Min("pk")).values_list("key", flat=True)]


def _text(value) -> str:
    return value if isinstance(value, str) else ""


def _drawable(text: str) -> str:
    # JSON carries lone surrogates, which no page can be encoded with.
    return text.encode("utf-8", "replace").decode("utf-8")


def _body(body) -> dict:
    try:
        body = json.loads(body)
    except (ValueError, RecursionError):
        return {}
    return body if isinstance(body, dict) else {}


def sender_of(rec: FediInboxActivity) -> dict:
    """Who sent the note, as its row says: ``address``, ``handle``, ``name``, ``server``."""
    actor = rec.held_actor if isinstance(rec.held_actor, dict) else {}
    address = _text(actor.get("id")) or _text(_body(rec.body).get("actor"))
    try:
        server = urlsplit(address).hostname or ""
    except ValueError:
        server = ""
    username = _text(actor.get("preferredUsername"))
    handle = f"@{username}@{server}" if username and server else address
    return {
        "address": bare(address),
        "handle": handle[:255],
        "name": _text(actor.get("name"))[:100],
        "server": server,
    }


def _anchors(keys) -> list[FediInboxActivity]:
    """The held rows the keys name, in the keys' order, each note once."""
    pks = [int(key) for key in keys if key.isdigit() and len(key) <= _KEY_DIGITS]
    found = {rec.pk: rec for rec in _held().filter(pk__in=pks).only("held_sender", "held_note_id")}
    anchors, seen = [], set()
    for pk in dict.fromkeys(pks):
        rec = found.get(pk)
        note = (rec.held_sender, rec.held_note_id or f"#{rec.pk}") if rec else None
        if note and note not in seen:
            seen.add(note)
            anchors.append(rec)
    return anchors


def _rows_of(anchor: FediInboxActivity) -> Q:
    if not anchor.held_note_id:
        return Q(pk=anchor.pk)
    return Q(held_sender=anchor.held_sender, held_note_id=anchor.held_note_id)


def held_groups(keys) -> list[dict]:
    """The held notes named by ``keys``, in that order, with what a moderator reads of each.

    What is read is the newest version: releasing a note lets every row of it
    through, its edits too, so the text a moderator reads is the one a member
    would see. ``versions`` says how many different deliveries it came as.
    """
    anchors = _anchors([str(key) for key in keys])
    if not anchors:
        return []
    within = _held().filter(reduce(or_, (_rows_of(anchor) for anchor in anchors)))
    by_note: dict[tuple, list[FediInboxActivity]] = {}
    for rec in within.defer("body", "headers").order_by("created_at", "pk"):
        by_note.setdefault((rec.held_sender, rec.held_note_id or f"#{rec.pk}"), []).append(rec)
    versions = {
        (row["held_sender"], row["note"]): row["versions"]
        for row in _notes(within).annotate(versions=Count(MD5("body"), distinct=True))
    }
    newest = {recs[-1].pk for recs in by_note.values()}
    bodies = dict(within.filter(pk__in=newest).values_list("pk", "body"))
    groups = []
    for anchor in anchors:
        note_key = (anchor.held_sender, anchor.held_note_id or f"#{anchor.pk}")
        recs = by_note.get(note_key)
        if not recs:
            continue
        note = _body(bodies.get(recs[-1].pk, "")).get("object")
        note = note if isinstance(note, dict) else {}
        codes = sorted(
            {code for rec in recs for code in rec.held_reasons or [] if isinstance(code, str)}
        )
        senders = [sender_of(rec) for rec in recs]
        groups.append(
            {
                "key": str(min(rec.pk for rec in recs)),
                "rows": recs,
                "sender": senders[-1],
                "senders": sorted({sender["address"] for sender in senders} - {""}),
                "text": visible_text(note.get("content") or note.get("name"))[:TEXT_MOST],
                "links": [
                    _drawable(link) for link in links_out(note, anchor.held_sender)[:LINKS_MOST]
                ],
                "codes": codes,
                "reasons": [REASON_WORDS.get(code, code) for code in codes],
                "addressed": len({rec.actor_id for rec in recs}),
                "versions": versions.get(note_key, 1),
                "received": recs[0].created_at,
            }
        )
    return groups
