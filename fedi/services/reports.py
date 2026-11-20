"""Reports: an account, and the posts it is about, put before this server's moderators.

A member's report always lands here. It may also go to the reported account's
own server as a ``Flag``, the activity Mastodon, Akkoma, Misskey and Bookwyrm
read for one, sent by this server's actor rather than the member's, so that the
member is never named there. Another server's ``Flag`` about one of ours lands
in the same list, and so does a notice from the public form.

Each report keeps a copy of what it is about as it read when it was made:
the account's name and words, and every post it names. The posts may be
withdrawn, edited or pruned since, and the moderators decide on what was
reported, not on what is left of it.
"""

from __future__ import annotations

import html
import uuid
from collections.abc import Iterable
from datetime import timedelta

import bleach
from django.db import transaction
from django.db.models import Max, Q
from django.dispatch import Signal
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from fedi.models import (
    NOTE_ID_MAX,
    REPORT_COMMENT_MAX,
    REPORT_POSTS_MAX,
    FediActivity,
    FediActor,
    FediInstanceActor,
    FediRemoteActivity,
    FediRemoteActor,
    FediReply,
    FediReport,
    FediReportedPost,
    ForwardState,
    ReportCategory,
    ReportOrigin,
    refuses_reports_from,
    server_of,
)
from fedi.services.blocks import kept_from
from fedi.services.reactions import (
    author_of,
    held_post,
    held_post_and_reach,
    known_post,
    minted_id,
)
from fedi.utils import AP_CONTEXT, address_in, sanitize_remote_html, storable
from fedi.utils_remote import is_local_iri, markup_within_reach, peer_link
from moviebuff.logs import log_evt

# Sent with ``report`` once a report is kept, from a member, the public form or
# another server: the staff is told of it by an app this one does not know.
report_filed = Signal()

# How many pictures and files of one post are kept, by address.
MEDIA_KEPT = 10
# Past every retry a delivery makes (fedi.tasks: eight, backing off to half an
# hour), a report still waiting to hear back may be sent on again.
FORWARD_GIVEN_UP_AFTER = timedelta(days=1)


def file_report(
    *,
    reporter,
    account: str,
    posts: Iterable[str] = (),
    comment: str = "",
    forward: bool = False,
    category: str = ReportCategory.OTHER,
    rules: Iterable[dict] = (),
    origin: str = ReportOrigin.MEMBER,
) -> FediReport:
    """Put ``account`` before the moderators, on behalf of ``reporter`` or of nobody here.

    ``forward`` sends the report on to the account's own server too, which only
    means something for an account kept there. ``posts`` are spelled the way
    their server minted them, which is the spelling it looks them up by.
    ``rules`` are the rules cited, as they read now (``{"id", "text"}``), and
    only for a report of a broken rule.
    """
    report = FediReport(
        origin=origin,
        reporter=reporter,
        account=account,
        posts=list(dict.fromkeys(post for post in posts if post))[:REPORT_POSTS_MAX],
        comment=comment[:REPORT_COMMENT_MAX],
        comment_shared=forward and origin == ReportOrigin.MEMBER,
        category=category,
        rules=list(rules) if category == ReportCategory.VIOLATION else [],
        ap_id=f"{FediInstanceActor.current().actor_id}/flags/{uuid.uuid4()}",
    )
    report.account_copy = account_copy(account)
    report.full_clean()
    report.save()
    _keep_copies(report)
    log_evt(
        "report.filed",
        origin=origin,
        account=account,
        posts=len(report.posts),
        forwarded=forward,
    )
    report_filed.send(sender=FediReport, report=report)
    if forward:
        pass_on(report)
    return report


def pass_on(report: FediReport) -> bool:
    """Send ``report`` on to the reported account's own server, once. Returns whether it goes.

    Never for an account of this server, and never twice: a report already on
    its way or delivered is not sent again, one that could not be delivered may
    be tried again. Whether it arrived is written on the report when the
    delivery ends.
    """
    if not report.account or is_local_iri(report.account):
        return False
    now = timezone.now()
    may_go = Q(forward__in=[ForwardState.NOT_ASKED, ForwardState.FAILED]) | Q(
        forward=ForwardState.PENDING, forward_asked_at__lt=now - FORWARD_GIVEN_UP_AFTER
    )
    claimed = FediReport.objects.filter(may_go, pk=report.pk).update(
        forward=ForwardState.PENDING, forward_asked_at=now
    )
    if not claimed:
        return False
    report.forward, report.forward_asked_at = ForwardState.PENDING, now
    payload = flag_payload(report)
    account, pk = report.account, report.pk
    transaction.on_commit(lambda: _send_as_the_server(account, payload, pk))
    return True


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


def reportable_posts(
    account: str, *, reader: FediActor, limit: int = REPORT_POSTS_MAX
) -> list[dict]:
    """Return the latest posts of ``account`` that ``reader`` may report, newest first.

    What the report form offers to tick: ``note_id`` as its server minted it,
    then ``published``, ``summary`` and ``excerpt`` to recognise it by. Posts
    and answers alike. An account kept from ``reader`` is read as anybody would
    read it, the block being what stops ``reader`` reading it as themselves.
    """
    from fedi.selectors import newest_per_note, readable_posts
    from moviebuff.visibility import readable

    apart = kept_from(reader, account)
    user = None if apart else reader.user
    found: dict[str, dict] = {}

    def keep(obj, note_id: str, when) -> None:
        if isinstance(obj, dict) and note_id and note_id not in found:
            found[note_id] = described_post(obj, note_id, when=when)

    if is_local_iri(account):
        ours = FediActivity.objects.filter(
            readable(user, owner="actor__user"),
            actor__actor_id=account,
            type__in=("Create", "Update"),
            deleted_at__isnull=True,
        ).exclude(object_id="")
        newest = ours.order_by().values("object_id").annotate(newest=Max("id")).values("newest")
        for row in ours.filter(id__in=newest).order_by("-created_at")[:limit]:
            keep((row.payload or {}).get("object"), row.object_id, row.created_at)
    else:
        peers = FediRemoteActivity.objects.filter(
            remote_actor_id=account, type__in=("Create", "Update")
        )
        for row in readable_posts(newest_per_note(peers), user).order_by("-created_at")[:limit]:
            keep((row.payload or {}).get("object"), row.object_id, row.created_at)
        answers = FediReply.objects.readable_by(None if apart else reader).filter(
            author_actor_id=account, deleted_at__isnull=True
        )
        for reply in answers.order_by("-published", "-id")[:limit]:
            keep(reply.raw or {}, reply.ap_id, reply.published)
    newest_first = sorted(
        found.values(),
        key=lambda post: post["published"] or timezone.now(),
        reverse=True,
    )
    return newest_first[:limit]


def described_post(post: dict, note_id: str, *, when=None) -> dict:
    """What a report form shows of a post to recognise it by, and the address it is sent as."""
    return {
        "note_id": minted_id(post, note_id),
        "published": _moment(post.get("published")) or when,
        "summary": _text(post.get("summary"))[:200],
        "excerpt": _text(post.get("content"))[:280],
    }


def flag_payload(report: FediReport) -> dict:
    """The ``Flag`` a report is sent on as: the account first, then the posts it is about.

    Neither its category nor the rules it cites: those are this server's own
    words for it, and no Flag a peer reads carries them. The words only when
    whoever wrote them asked for the report to go there.
    """
    return {
        "@context": AP_CONTEXT,
        "id": report.ap_id,
        "type": "Flag",
        "actor": FediInstanceActor.current().actor_id,
        "content": report.comment if report.comment_shared else "",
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
    if len(ap_id) > NOTE_ID_MAX or len(sender) > NOTE_ID_MAX:
        # Kept, it would fail on every try; refused, it is refused once.
        log_evt("report.received.too_long", sent_by=sender[:200])
        return None
    if refuses_reports_from(server_of(sender)):
        log_evt("report.received.refused", sent_by=sender)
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
    # are kept as text, and the pages escape them where they show them.
    words = content if isinstance(content, str) else ""
    comment = html.unescape(bleach.clean(markup_within_reach(words), tags=[], strip=True))
    with transaction.atomic():
        report, made = FediReport.objects.get_or_create(
            ap_id=ap_id,
            defaults={
                "origin": ReportOrigin.SERVER,
                "sent_by": sender,
                "account": account,
                "account_copy": account_copy(account),
                "posts": list(dict.fromkeys(post for post, author in posts if author == account))[
                    :REPORT_POSTS_MAX
                ],
                "comment": comment.strip()[:REPORT_COMMENT_MAX],
            },
        )
        if made:
            _keep_copies(report)
    if made:
        log_evt("report.received", sent_by=sender, account=account, posts=len(report.posts))
        report_filed.send(sender=FediReport, report=report)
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


def account_copy(account: str) -> dict:
    """What ``account`` shows of itself now: its name, handle, words and picture."""
    if is_local_iri(account):
        actor = (
            FediActor.objects.filter(actor_id=account)
            .select_related("user", "user__userprofile")
            .first()
        )
        if actor is None:
            return {}
        profile = getattr(actor.user, "userprofile", None)
        return {
            "name": getattr(profile, "display_name", "") or actor.user.username,
            "handle": f"@{actor.user.username}",
            # Typed as text and kept so: the page escapes it.
            "summary": getattr(profile, "summary", "") or "",
            "summary_is_html": False,
            "avatar": getattr(profile, "avatar_url", "") or "",
        }
    remote = FediRemoteActor.objects.filter(id=account).first()
    if remote is None:
        return {}
    return {
        "name": remote.display_name or remote.username,
        "handle": f"@{remote.username}@{remote.host}",
        "summary": sanitize_remote_html(remote.summary),
        "summary_is_html": True,
        "avatar": peer_link(remote.avatar_url),
        "url": peer_link(remote.profile_url),
    }


def _keep_copies(report: FediReport) -> None:
    """Copy every post ``report`` names as it reads now, whoever it was written for."""
    FediReportedPost.objects.bulk_create(
        [_copy_of(report, note_id) for note_id in report.posts], ignore_conflicts=True
    )


def _copy_of(report: FediReport, note_id: str) -> FediReportedPost:
    post, reach = held_post_and_reach(note_id)
    if post is None:
        return FediReportedPost(report=report, note_id=note_id, missing=True)
    in_reply_to = post.get("inReplyTo")
    if isinstance(in_reply_to, dict):
        in_reply_to = in_reply_to.get("id")
    return FediReportedPost(
        report=report,
        note_id=note_id,
        url=_link(post.get("url")) or _link(note_id),
        published=_moment(post.get("published")),
        summary=_text(post.get("summary")),
        content=sanitize_remote_html(post.get("content") or ""),
        media=_media(post.get("attachment")),
        reach=reach,
        in_reply_to=in_reply_to[:NOTE_ID_MAX] if isinstance(in_reply_to, str) else "",
    )


def _moment(value):
    """A post's ``published``, when it names an instant: a date without a zone names none."""
    try:
        moment = parse_datetime(value) if isinstance(value, str) else None
    except ValueError:
        return None
    return storable(moment) if moment is not None and timezone.is_aware(moment) else None


def _text(value) -> str:
    if not isinstance(value, str):
        return ""
    stripped = bleach.clean(markup_within_reach(value), tags=[], strip=True)
    return " ".join(html.unescape(stripped).split())


def _link(value) -> str:
    """The first ``https`` address in a ``url`` or ``href``, however a server wrote it."""
    if isinstance(value, list):
        value = value[0] if value else ""
    if isinstance(value, dict):
        value = value.get("href") or value.get("url") or ""
    if peer_link(value).startswith("https://") and len(value) <= NOTE_ID_MAX:
        return value
    return ""


def _media(attachments) -> list[dict]:
    if isinstance(attachments, dict):
        attachments = [attachments]
    if not isinstance(attachments, list):
        return []
    kept = []
    for item in attachments:
        if not isinstance(item, dict):
            continue
        address = _link(item.get("url")) or _link(item.get("href"))
        if not address:
            continue
        kept.append(
            {
                "url": address,
                "type": str(item.get("mediaType") or item.get("type") or "")[:100],
                "name": _text(item.get("name"))[:500],
            }
        )
        if len(kept) == MEDIA_KEPT:
            break
    return kept


def _send_as_the_server(target_actor_id: str, payload: dict, report_pk: int) -> None:
    """Queue the delivery, signed as this server, and have its end written on the report."""
    from fedi.tasks import report_not_passed_on, report_passed_on, send_to_actor

    try:
        send_to_actor.apply_async(
            args=[None, target_actor_id, payload],
            link=report_passed_on.s(report_pk),
            link_error=report_not_passed_on.s(report_pk),
        )
    except Exception as exc:  # pragma: no cover - broker outage
        log_evt("task.enqueue.failed", task=send_to_actor.name, error=type(exc).__name__)
        record_passed_on(report_pk, delivered=False)


def record_passed_on(report_pk: int, *, delivered: bool) -> None:
    """Write on a report whether the server it was sent on to took it."""
    FediReport.objects.filter(pk=report_pk, forward=ForwardState.PENDING).update(
        forward=ForwardState.SENT if delivered else ForwardState.FAILED
    )
    log_evt("report.passed_on", report=report_pk, delivered=delivered)


def forget_old_copies(*, closed_before) -> int:
    """Delete the copies of the posts of reports closed before ``closed_before``."""
    removed, _ = FediReportedPost.objects.filter(report__resolved_at__lt=closed_before).delete()
    return removed


def anonymise_old_reports(*, closed_before) -> int:
    """Strip reports closed before ``closed_before`` of whom and what they were about.

    What stays is what a count of them needs: where they came from, their
    category, when they were made and closed, and how they ended.
    """
    return (
        FediReport.objects.filter(resolved_at__lt=closed_before)
        .exclude(account="", reporter__isnull=True, sent_by="", comment="")
        .update(
            reporter=None,
            resolved_by=None,
            sent_by="",
            account="",
            account_copy={},
            posts=[],
            comment="",
        )
    )
