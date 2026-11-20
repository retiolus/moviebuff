"""What the accounts pages read: the accounts of other servers this one knows, kept or not."""

from dataclasses import dataclass

from django.db.models import CharField, Exists, F, Func, Max, OuterRef, Q, Subquery, Value
from django.db.models.fields.json import KT
from django.db.models.functions import Coalesce, Concat, Lower

from fedi.models import (
    FediAccountBlock,
    FediFollower,
    FediFollowing,
    FediRemoteActivity,
    FediRemoteActor,
    FediRemovedPost,
    FediReply,
    FediReport,
    FediServer,
    server_of,
)
from fedi.selectors import described_account, newest_per_note
from fedi.services.accounts import bare
from fedi.services.spam import quoted_text
from fedi.utils import actor_spellings, normalize_ap_id
from fedi.utils_remote import peer_link

from .models import AccountNote, ModerationAction
from .selectors_servers import blocks_covering

ACCOUNT_STATES = ("limited", "suspended")
ACCOUNT_SORTS = ("seen", "name", "server")
STATE_SEVERITY = {
    "limited": FediAccountBlock.Severity.LIMIT,
    "suspended": FediAccountBlock.Severity.SUSPEND,
}
# The kinds whose target is a post, which say whose in their data.
POST_KINDS = (ModerationAction.Kind.POST_REMOVED, ModerationAction.Kind.POST_RESTORED)
RECENT = 20
SNIPPET = 240


def _bare(field) -> Func:
    """``field`` without its trailing slash, as a block keeps an address."""
    return Func(field, Value("/"), function="RTRIM", output_field=CharField())


def _actor_of_block(field: str):
    """A subquery reading ``field`` of the account row a block is about, if this server has one."""
    # Spelled both ways rather than trimmed, so the primary key finds the row.
    slashed = Concat(OuterRef("actor_id"), Value("/"), output_field=CharField())
    row = FediRemoteActor.objects.filter(Q(id=OuterRef("actor_id")) | Q(id=slashed))
    return Subquery(row.values(field)[:1])


def _typed_account(words: str) -> Q:
    name, _, host = words.lstrip("@").partition("@")
    found = (
        Q(username__icontains=words)
        | Q(display_name__icontains=words)
        | Q(id__icontains=words)
        | Q(host__icontains=words)
    )
    if host:
        found |= Q(username__icontains=name, host__icontains=host)
    return found


def _followed_from_here(address) -> Exists:
    """Whether a member of this server follows the account at ``address``, however spelled."""
    return Exists(
        FediFollowing.objects.annotate(followed=_bare(F("remote_actor_id"))).filter(
            followed=_bare(address), state=FediFollowing.ACCEPTED
        )
    )


def account_list(
    *,
    state: str = "",
    words: str = "",
    server: str = "",
    followed: bool = False,
    sort: str = "seen",
):
    """Return the accounts of other servers: all those held, or those kept away.

    Kept away, the blocks are the rows, so that an account purged, which has no
    row of its own any more, is still there. ``sort`` is one of
    :data:`ACCOUNT_SORTS`, newest seen first by default.
    """
    if state in STATE_SEVERITY:
        blocks = FediAccountBlock.objects.filter(severity=STATE_SEVERITY[state]).annotate(
            shown_username=_actor_of_block("username"),
            shown_name=_actor_of_block("display_name"),
            shown_host=_actor_of_block("host"),
            shown_avatar=_actor_of_block("avatar_url"),
        )
        if server:
            blocks = blocks.filter(actor_id__istartswith=f"https://{server}/")
        if words:
            blocks = blocks.filter(
                Q(handle__icontains=words)
                | Q(actor_id__icontains=words)
                | Q(shown_username__icontains=words)
                | Q(shown_name__icontains=words)
            )
        if followed:
            blocks = blocks.filter(_followed_from_here(OuterRef("actor_id")))
        if sort == "name":
            return blocks.order_by(Lower(Coalesce("shown_username", "handle")), "actor_id")
        if sort == "server":
            return blocks.order_by("actor_id")
        # A purged account has no row left to say when it was first seen.
        return blocks.annotate(first_seen=_actor_of_block("created_at")).order_by(
            F("first_seen").desc(nulls_last=True), "-created_at", "-pk"
        )
    held = FediRemoteActor.objects.annotate(
        kept=Subquery(
            FediAccountBlock.objects.filter(actor_id=_bare(OuterRef("id"))).values("severity")[:1]
        )
    )
    if server:
        held = held.filter(server=server)
    if words:
        held = held.filter(_typed_account(words))
    if followed:
        held = held.filter(_followed_from_here(OuterRef("id")))
    if sort == "name":
        return held.order_by(Lower("username"), "host", "id")
    if sort == "server":
        return held.order_by("server", Lower("username"), "id")
    return held.order_by("-created_at", "id")


def account_rows(rows) -> list[dict]:
    """Say, for each row of :func:`account_list`, what a line of the list shows."""
    shown = []
    for row in rows:
        if isinstance(row, FediAccountBlock):
            username, host = row.shown_username, row.shown_host
            handle = f"@{username}@{host}" if username and host else row.handle
            shown.append(
                {
                    "address": row.actor_id,
                    "handle": handle or row.actor_id,
                    "name": row.shown_name or "",
                    "avatar": peer_link(row.shown_avatar or ""),
                    "server": server_of(row.actor_id),
                    "severity": row.severity,
                    "purged": row.purged_at is not None,
                }
            )
        else:
            shown.append(
                {
                    "address": bare(row.id),
                    "handle": f"@{row.username}@{row.host}",
                    "name": row.display_name,
                    "avatar": peer_link(row.avatar_url),
                    "server": row.server,
                    "severity": row.kept,
                    "purged": False,
                }
            )
    return shown


@dataclass
class Account:
    """One account of another server, by its address, with what this server holds of it."""

    address: str
    actor: FediRemoteActor | None
    block: FediAccountBlock | None

    @property
    def spellings(self) -> set[str]:
        return actor_spellings(self.address)

    @property
    def server(self) -> str:
        return self.actor.server if self.actor else server_of(self.address)


def account_known(address: str) -> bool:
    """Whether this server holds, blocks, was reported or logged anything about ``address``."""
    spellings = actor_spellings(address)
    return (
        FediRemoteActor.objects.filter(id__in=spellings).exists()
        or FediAccountBlock.objects.filter(actor_id=bare(address)).exists()
        or FediReport.objects.filter(account__in=spellings).exists()
        or account_history(address).exists()
    )


def account_of(address: str) -> Account:
    address = bare(address)
    return Account(
        address=address,
        actor=FediRemoteActor.objects.filter(id__in=actor_spellings(address)).first(),
        block=FediAccountBlock.objects.filter(actor_id=address).first(),
    )


def account_handle(account: Account) -> str:
    """``@name@host`` as the account is known now, or as it was when it was blocked."""
    if account.actor is not None:
        return f"@{account.actor.username}@{account.actor.host}"
    if account.block is not None and account.block.handle:
        return account.block.handle
    return described_account(account.address)["handle"]


def server_has_page(host: str) -> bool:
    return bool(host) and (
        FediServer.objects.filter(host=host).exists() or bool(blocks_covering(host))
    )


def account_figures(account: Account) -> dict:
    """How much of the account this server holds, and how far it is tied to it."""
    spellings = account.spellings
    return {
        "posts": newest_per_note(
            FediRemoteActivity.objects.filter(remote_actor_id__in=spellings)
        ).count(),
        "answers": FediReply.objects.filter(
            author_actor_id__in=spellings, deleted_at__isnull=True
        ).count(),
        "followed_by_members": FediFollowing.objects.filter(remote_actor_id__in=spellings).count(),
        "following_members": FediFollower.objects.filter(remote_actor_id__in=spellings).count(),
        "reports_about": FediReport.objects.filter(account__in=spellings).count(),
        "removed": FediRemovedPost.objects.filter(author_id=account.address).count(),
    }


def open_reports_about(account: Account):
    return FediReport.objects.filter(account__in=account.spellings, resolved_at__isnull=True)


def _text(html: str) -> str:
    return quoted_text(html)[:SNIPPET]


def _post_link(note_id: str, url) -> str:
    """Where a post opens: the page its note names, else its address."""
    return (peer_link(url) if isinstance(url, str) else "") or peer_link(note_id)


def _post_shown(row: FediRemoteActivity) -> dict:
    note = row.payload.get("object") if isinstance(row.payload, dict) else None
    note = note if isinstance(note, dict) else {}
    return {
        "note_id": row.object_id,
        "text": _text(note.get("content") or note.get("name") or ""),
        "warning": _text(note.get("summary") or ""),
        "when": row.published_at or row.created_at,
        "url": _post_link(row.object_id, note.get("url")),
    }


def _answer_shown(row: FediReply) -> dict:
    return {
        "note_id": row.ap_id,
        "text": _text(row.content_html),
        "warning": "",
        "when": row.published,
        "url": peer_link(row.ap_id),
    }


def _held_shown(note_ids, authors=None) -> dict[str, dict]:
    """What is held of each of ``note_ids``, post or answer, by note id; by ``authors`` only."""
    posts = newest_per_note(FediRemoteActivity.objects.filter(object_id__in=note_ids))
    answers = FediReply.objects.filter(ap_id__in=note_ids, deleted_at__isnull=True)
    if authors is not None:
        posts = posts.filter(remote_actor_id__in=authors)
        answers = answers.filter(author_actor_id__in=authors)
    shown = {row.object_id: _post_shown(row) for row in posts}
    shown.update({row.ap_id: _answer_shown(row) for row in answers})
    return shown


def recent_posts(account: Account) -> list[dict]:
    """The account's latest posts held here, those not removed, each as ``note_id``, ``text``…"""
    rows = newest_per_note(
        FediRemoteActivity.objects.filter(remote_actor_id__in=account.spellings).exclude(
            object_id__in=FediRemovedPost.objects.values("note_id")
        )
    ).order_by("-created_at", "-pk")[:RECENT]
    return [_post_shown(row) for row in rows]


def recent_answers(account: Account) -> list[dict]:
    """The account's latest answers held here, those not removed."""
    rows = (
        FediReply.objects.filter(author_actor_id__in=account.spellings, deleted_at__isnull=True)
        .exclude(ap_id__in=FediRemovedPost.objects.values("note_id"))
        .order_by("-published", "-pk")[:RECENT]
    )
    return [_answer_shown(row) for row in rows]


def held_post(account: Account, note_id: str) -> dict | None:
    """One post or answer of the account held here, removed or not, or ``None``."""
    return _held_shown([note_id], account.spellings).get(note_id)


def removed_posts(account: Account) -> list[dict]:
    """The posts and answers of the account a moderator removed, with what is held of them.

    ``when`` is when it was removed.
    """
    removed = list(FediRemovedPost.objects.filter(author_id=account.address))
    held = _held_shown([row.note_id for row in removed])
    return [
        {
            "note_id": row.note_id,
            "text": "",
            "warning": "",
            "url": peer_link(row.note_id),
            **held.get(row.note_id, {}),
            "when": row.removed_at,
        }
        for row in removed
    ]


def posts_named(note_ids) -> dict[str, dict]:
    """Where each of ``note_ids`` can be opened, by note id, and the log line removing it now.

    ``removal`` is the primary key of the latest line that removed the post, when it
    still is removed: an older line was undone since, whatever its kind says.
    """
    ids = list(note_ids)
    if not ids:
        return {}
    # The page a note names, read in the database: a log page names up to fifty posts.
    urls = dict(
        newest_per_note(FediRemoteActivity.objects.filter(object_id__in=ids))
        .annotate(url=KT("payload__object__url"))
        .values_list("object_id", "url")
    )
    removed = set(FediRemovedPost.objects.filter(note_id__in=ids).values_list("note_id", flat=True))
    lines = (
        ModerationAction.objects.filter(
            kind=ModerationAction.Kind.POST_REMOVED,
            target_ref__in=[f"post:{note_id}" for note_id in removed],
        )
        .values("target_ref")
        .annotate(last=Max("pk"))
    )
    removals = {line["target_ref"].removeprefix("post:"): line["last"] for line in lines}
    return {
        note_id: {
            "url": _post_link(note_id, urls.get(note_id)),
            "removal": removals.get(note_id),
        }
        for note_id in ids
    }


def held_notes(address: str, note_ids) -> list[str]:
    """Those of ``note_ids`` that are posts or answers of the account held here, in order.

    Spelled as they are held, which a report does not do: it keeps each id as its
    server minted it, NeoDB's with a trailing slash.
    """
    ids = list(dict.fromkeys(normalize_ap_id(note_id) for note_id in note_ids))
    spellings = actor_spellings(address)
    held = set(
        FediRemoteActivity.objects.filter(
            remote_actor_id__in=spellings, object_id__in=ids
        ).values_list("object_id", flat=True)
    ) | set(
        FediReply.objects.filter(
            author_actor_id__in=spellings, ap_id__in=ids, deleted_at__isnull=True
        ).values_list("ap_id", flat=True)
    )
    return [note_id for note_id in ids if note_id in held]


def account_notes(address: str):
    return AccountNote.objects.filter(actor_id=bare(address))


def account_history(address: str):
    """What the staff did about the account and its posts, oldest first."""
    address = bare(address)
    return ModerationAction.objects.filter(
        Q(target_ref=f"account:{address}") | Q(kind__in=POST_KINDS, data__account=address)
    ).order_by("created_at", "pk")
