"""Reports: an account, and the posts it is about, put before this server's moderators.

A member's report always lands here. It may also go to the reported account's
own server as a ``Flag``, the activity Mastodon, Akkoma, Misskey and Bookwyrm
read for one, sent by this server's actor rather than the member's, so that the
member is never named there. Another server's ``Flag`` about one of ours lands
in the same list.
"""

from __future__ import annotations

import html
import uuid
from collections.abc import Iterable

import bleach
from django.db import transaction
from django.db.models import Q, QuerySet
from django.utils import timezone

from fedi.models import (
    REPORT_COMMENT_MAX,
    FediActivity,
    FediActor,
    FediInstanceActor,
    FediReply,
    FediReport,
)
from fedi.services.blocks import kept_from
from fedi.services.reactions import author_of, held_post, known_post
from fedi.utils import AP_CONTEXT, address_in
from fedi.utils_remote import is_local_iri, markup_within_reach
from moviebuff.logs import log_evt

# What FediReport's URLFields hold. A database refuses a longer one on every try.
FLAG_ADDRESS_MAX = 200


def file_report(
    *, reporter, account: str, posts: Iterable[str] = (), comment: str = "", forward: bool = False
) -> FediReport:
    """Put ``account`` before the moderators on behalf of ``reporter``, a member.

    ``forward`` sends the report on to the account's own server too, which only
    means something for an account kept there. ``posts`` are spelled the way
    their server minted them, which is the spelling it looks them up by.
    """
    forward = forward and not is_local_iri(account)
    report = FediReport.objects.create(
        reporter=reporter,
        account=account,
        posts=list(dict.fromkeys(post for post in posts if post)),
        comment=comment[:REPORT_COMMENT_MAX],
        ap_id=f"{FediInstanceActor.current().actor_id}/flags/{uuid.uuid4()}",
        forwarded=forward,
    )
    log_evt("report.filed", account=account, posts=len(report.posts), forwarded=forward)
    if forward:
        payload = flag_payload(report)
        transaction.on_commit(lambda: _send_as_the_server(account, payload))
    return report


def reportable_post(note_id: str, *, reader: FediActor) -> dict | None:
    """Return a post ``reader`` may report, or ``None``.

    One they may read, or one by an account kept from them: blocking somebody
    and then reporting what made one block them is the usual order, and the
    block is what stops the post being read.
    """
    post = known_post(note_id, reader=reader)
    if post is not None:
        return post
    held = held_post(note_id)
    if held is not None and kept_from(reader, author_of(held)):
        return held
    return None


def flag_payload(report: FediReport) -> dict:
    """The ``Flag`` a report is sent on as: the account first, then the posts it is about."""
    return {
        "@context": AP_CONTEXT,
        "id": report.ap_id,
        "type": "Flag",
        "actor": FediInstanceActor.current().actor_id,
        "content": report.comment,
        "object": [report.account, *report.posts],
    }


def take_report(activity: dict, sender: str) -> FediReport | None:
    """Keep the ``Flag`` another server sent about one of ours. Returns it, or ``None``.

    Kept only when it names an account or a post of this server, or an answer
    to one of ours: what it says about anybody else's is not ours to moderate.
    """
    ap_id = activity.get("id")
    if not isinstance(ap_id, str) or not ap_id or not sender:
        return None
    if len(ap_id) > FLAG_ADDRESS_MAX or len(sender) > FLAG_ADDRESS_MAX:
        log_evt("report.received.too_long", sent_by=sender[:FLAG_ADDRESS_MAX])
        return None
    named = activity.get("object")
    named = named if isinstance(named, list) else [named]
    named = [
        address_in(item.get("id") if isinstance(item, dict) else item)
        for item in named
        if isinstance(item, str | dict)
    ]
    ours = [address for address in named if address and is_local_iri(address)]
    accounts = list(FediActor.objects.filter(actor_id__in=ours).values_list("actor_id", flat=True))
    # A post's own publication, never a boost or a reaction of somebody else's
    # that names it too: those would put the report on whoever boosted it.
    posts = list(
        FediActivity.objects.filter(Q(ap_id__in=ours) | Q(object_id__in=ours))
        .filter(type__in=("Create", "Update"))
        .values_list("object_id", "actor__actor_id")
        .distinct()
    )
    if not accounts and not posts:
        posts = _answers_to_ours(named)
    account = accounts[0] if accounts else (posts[0][1] if posts else "")
    if not account:
        log_evt("report.received.unknown", sent_by=sender, flag=ap_id)
        return None
    content = activity.get("content")
    # Mastodon sends the words as plain text, others as HTML: either way they
    # are kept as text, and the admin escapes them where it shows them.
    words = content if isinstance(content, str) else ""
    comment = html.unescape(bleach.clean(markup_within_reach(words), tags=[], strip=True))
    report, made = FediReport.objects.get_or_create(
        ap_id=ap_id,
        defaults={
            "sent_by": sender,
            "account": account,
            "posts": [post for post, author in posts if author == account],
            "comment": comment.strip()[:REPORT_COMMENT_MAX],
        },
    )
    if made:
        log_evt("report.received", sent_by=sender, account=account, posts=len(report.posts))
    return report


def _answers_to_ours(addresses: list[str]) -> list[tuple[str, str]]:
    """Pair each of ``addresses`` that answers one of ours with its author.

    Mastodon passes a report on to the server whatever it reports was written
    to, so that the moderators of an account harassed from elsewhere hear of it;
    what such a report is about is a peer's answer, held here as one.
    """
    return list(
        FediReply.objects.filter(ap_id__in=addresses)
        .answering_ours()
        .values_list("ap_id", "author_actor_id")
    )


def resolve(reports: QuerySet[FediReport], *, by) -> int:
    """Mark reports dealt with, by ``by``. Returns how many were still open."""
    return reports.filter(resolved_at__isnull=True).update(
        resolved_at=timezone.now(), resolved_by=by
    )


def _send_as_the_server(target_actor_id: str, payload: dict) -> None:
    from fedi.tasks import _queue, send_to_actor

    _queue(send_to_actor, None, target_actor_id, payload)
