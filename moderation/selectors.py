"""What the moderation pages read: what is waiting, the log, the roles and who holds them."""

import re
import uuid
from urllib.parse import urlsplit

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db.models import Count, IntegerField, OuterRef, Q, Subquery, Value
from django.db.models.functions import Coalesce
from django.urls import Resolver404, resolve
from django.utils import timezone

from fedi.audience import OPEN_VISIBILITIES
from fedi.models import (
    FediActivity,
    FediActor,
    FediRemoteActivity,
    FediRemoteActor,
    FediRemoteList,
    FediReply,
    FediReport,
    FediReportedPost,
    ReportCategory,
    ReportOrigin,
)
from fedi.services.reactions import held_post, known_post, minted_id
from fedi.utils import absolute_url, actor_spellings, normalize_ap_id
from fedi.utils_remote import address_spellings, is_local_iri, peer_link
from lists.models import List
from moviebuff.mail import can_send
from users.selectors_sign_ups import waiting_for_moderators

from .access import capabilities_of
from .models import (
    Announcement,
    AnnouncementDismissal,
    Capability,
    InstanceInfo,
    ModerationAction,
    Role,
    ServerRule,
    StaffMember,
)
from .selectors_appeals import pending_appeal_count
from .selectors_spam import held_note_count


def waiting_for(user) -> list[dict]:
    """Return what is waiting on a moderator, limited to what ``user`` may handle.

    Each entry is ``{"key", "count"}``; a queue ``user`` may not handle is left
    out rather than counted, since a number they can do nothing about is noise.
    """
    held = capabilities_of(user)
    waiting = []
    if Capability.MANAGE_REPORTS in held:
        waiting.append(
            {"key": "reports", "count": FediReport.objects.filter(resolved_at__isnull=True).count()}
        )
    if Capability.MANAGE_REPORTS in held:
        waiting.append({"key": "held", "count": held_note_count()})
    if Capability.MANAGE_APPEALS in held:
        waiting.append({"key": "appeals", "count": pending_appeal_count()})
    if Capability.MANAGE_SIGN_UPS in held:
        waiting.append({"key": "sign_ups", "count": waiting_for_moderators().count()})
    return waiting


# The groups the log can be narrowed to, each the kinds it covers.
LOG_GROUPS = {
    "roles": [kind for kind in ModerationAction.Kind.values if kind.startswith("role.")],
    "accounts": [
        kind
        for kind in ModerationAction.Kind.values
        if kind.startswith(("account.", "post.", "entry.", "appeal."))
    ],
    "reports": [kind for kind in ModerationAction.Kind.values if kind.startswith("report.")],
    "sign_ups": [
        kind for kind in ModerationAction.Kind.values if kind.startswith(("sign_up.", "invite."))
    ],
    "servers": [
        kind for kind in ModerationAction.Kind.values if kind.startswith(("domain.", "server."))
    ],
    "server": [
        kind
        for kind in ModerationAction.Kind.values
        if kind.startswith(("rule.", "instance.", "announcement."))
    ],
    "held": [
        kind for kind in ModerationAction.Kind.values if kind.startswith(("mention.", "hashtag."))
    ],
}


def log_lines(*, group: str = "", by: str = ""):
    """Return the log, newest first, narrowed to a group of kinds and to an author."""
    lines = ModerationAction.objects.select_related("by")
    if group in LOG_GROUPS:
        lines = lines.filter(kind__in=LOG_GROUPS[group])
    if by:
        lines = lines.filter(by_label__iexact=by)
    return lines


def roles_with_holders():
    """Return every role, highest first, with how many hold it and who."""
    return Role.objects.annotate(holder_count=Count("holders")).prefetch_related("holders__user")


def superusers():
    """Return the accounts standing above every role, in the order of their names."""
    return get_user_model().objects.filter(is_superuser=True, is_active=True).order_by("username")


def holders_of(role: Role):
    return StaffMember.objects.filter(role=role).select_related("user", "granted_by")


def member_named(username: str):
    """Return the active local account called ``username``, whatever its case, or ``None``."""
    name = username.strip().lstrip("@")
    if not name:
        return None
    return get_user_model().objects.filter(Q(username__iexact=name), is_active=True).first()


# The cache key of the announcements running or still to come, under the
# generation that every change moves on (services.instance).
LIVE_ANNOUNCEMENTS = "moderation:announcements:live:{generation}"
ANNOUNCEMENTS_GENERATION = "moderation:announcements:generation"
# The signed cookie where a reader keeps the announcements they closed: a visitor
# has no account to keep them on, and a session row per visitor would cost the
# database one row per click.
CLOSED_COOKIE = "moviebuff_closed"
CLOSED_COOKIE_SALT = "moderation.announcements.closed"
CLOSED_COOKIE_AGE = 30 * 24 * 3600
# How long the list is trusted before it is read again; every change moves past
# it at once.
LIVE_FOR = 300


def active_rules():
    return ServerRule.objects.filter(retired_at__isnull=True)


def instance_info() -> InstanceInfo:
    """Return what the server says about itself; an empty one until the staff writes it."""
    return InstanceInfo.objects.filter(pk=1).first() or InstanceInfo(pk=1)


def what_is_missing(info: InstanceInfo) -> list[str]:
    """Name what the About page and its companions still lack, for whoever can write it."""
    missing = []
    if not active_rules().exists():
        missing.append("rules")
    if not info.contact_email:
        missing.append("contact")
    if not info.host:
        missing.append("host")
    if not info.terms:
        missing.append("terms")
    if not info.privacy:
        missing.append("privacy")
    if not can_send():
        missing.append("mail")
    return missing


def _live_announcements() -> list[Announcement]:
    """Return the announcements running or still to come, read from the cache when it holds them."""
    # A generation lost from the cache is replaced by a new one, never by a
    # default an old list may still be filed under.
    generation = cache.get_or_set(ANNOUNCEMENTS_GENERATION, lambda: uuid.uuid4().hex, None)
    key = LIVE_ANNOUNCEMENTS.format(generation=generation)
    live = cache.get(key)
    if live is None:
        now = timezone.now()
        live = [
            a
            for a in Announcement.objects.filter(
                Q(ends_at__isnull=True) | Q(ends_at__gt=now)
            ).order_by("starts_at", "pk")
            if not a.is_over(now)
        ]
        cache.set(key, live, LIVE_FOR)
    return live


def running_announcements() -> list[Announcement]:
    now = timezone.now()
    return [a for a in _live_announcements() if a.starts_at <= now and not a.is_over(now)]


def closed_in_cookie(request) -> set[int]:
    """Return the announcements this browser was told to keep closed."""
    raw = request.get_signed_cookie(CLOSED_COOKIE, default="", salt=CLOSED_COOKIE_SALT)
    return {int(part) for part in raw.split(",") if part.isdigit()}


def announcements_for(request) -> list[Announcement]:
    """Return the running announcements this reader has not closed, here or on their account."""
    running = running_announcements()
    if not running:
        return []
    closed = closed_in_cookie(request)
    if request.user.is_authenticated:
        closed |= set(
            AnnouncementDismissal.objects.filter(
                user=request.user, announcement__in=[a.pk for a in running]
            ).values_list("announcement_id", flat=True)
        )
    return [a for a in running if a.pk not in closed]


# What the list of reports can be narrowed to, besides an account and words.
REPORT_STATES = ("open", "closed", "all")
REPORT_PLACES = ("here", "elsewhere")


def report_queue(
    *,
    state: str = "open",
    origin: str = "",
    category: str = "",
    place: str = "",
    server: str = "",
    account: str = "",
    words: str = "",
    sender: str = "",
    newest_first: bool | None = None,
):
    """Return the reports, narrowed, oldest first while open and newest first once closed.

    ``newest_first`` turns either around: open and all are read by when they came
    in, closed ones by when they were closed.

    Each carries ``others_open``, how many other open reports are about the
    same account, and ``copies``, how many posts it carries: one query for the
    page however many rows it shows.
    """
    reports = FediReport.objects.select_related("reporter", "resolved_by", "notice")
    if newest_first is None:
        newest_first = state != "open"
    when = "resolved_at" if state == "closed" else "created_at"
    if state == "open":
        reports = reports.filter(resolved_at__isnull=True)
    elif state == "closed":
        reports = reports.filter(resolved_at__isnull=False)
    reports = reports.order_by(*((f"-{when}", "-pk") if newest_first else (when, "pk")))
    if origin in ReportOrigin.values:
        reports = reports.filter(origin=origin)
    if category in ReportCategory.values:
        reports = reports.filter(category=category)
    ours = f"{settings.ACTIVITYPUB_DOMAIN}/"
    if place == "here":
        reports = reports.filter(account__startswith=ours)
    elif place == "elsewhere":
        reports = reports.exclude(account__startswith=ours)
    if server:
        reports = reports.filter(account__istartswith=f"https://{server}/")
    if account:
        reports = reports.filter(account__in=actor_spellings(account))
    if sender:
        reports = reports.filter(sent_by__istartswith=f"https://{sender}/")
    if words:
        reports = reports.filter(
            Q(comment__icontains=words)
            | Q(account__icontains=words)
            | Q(account_copy__handle__icontains=words)
        )
    others = (
        FediReport.objects.filter(account=OuterRef("account"), resolved_at__isnull=True)
        .exclude(pk=OuterRef("pk"))
        .exclude(account="")
        .order_by()
        .values("account")
        .annotate(n=Count("pk"))
        .values("n")
    )
    copies = (
        FediReportedPost.objects.filter(report=OuterRef("pk"))
        .order_by()
        .values("report")
        .annotate(n=Count("pk"))
        .values("n")
    )
    return reports.annotate(
        others_open=Coalesce(Subquery(others, output_field=IntegerField()), Value(0)),
        copies=Coalesce(Subquery(copies, output_field=IntegerField()), Value(0)),
    )


def account_as_drawn(report: FediReport) -> dict:
    """What a report kept of its account, with only the addresses a browser opens as pages.

    A copy holds what a peer's document said when it was made, and may predate
    the rule for it: drawing is held to the rule as well as storing.
    """
    copy = report.account_shown
    return {**copy, "avatar": peer_link(copy["avatar"]), "url": peer_link(copy["url"])}


def snapshots_as_drawn(report: FediReport) -> list[FediReportedPost]:
    """The posts a report kept, with only the addresses a browser opens as pages."""
    snapshots = list(report.snapshots.all())
    for snapshot in snapshots:
        snapshot.url = peer_link(snapshot.url)
        snapshot.media = [
            item for item in snapshot.media if isinstance(item, dict) and peer_link(item.get("url"))
        ]
    return snapshots


# What a moderator does about an account from a report's page, and says so in the line's data.
ACTIONS_FROM_A_REPORT = (
    ModerationAction.Kind.ACCOUNT_WARNED,
    ModerationAction.Kind.ACCOUNT_LIMITED,
    ModerationAction.Kind.ACCOUNT_FROZEN,
    ModerationAction.Kind.ACCOUNT_SUSPENDED,
    ModerationAction.Kind.POST_REMOVED,
    ModerationAction.Kind.ENTRY_REMOVED,
)


def report_history(report: FediReport):
    """Return what the staff did with ``report``, oldest first."""
    return ModerationAction.objects.filter(
        Q(target_ref=f"report:{report.pk}")
        | Q(kind__in=ACTIONS_FROM_A_REPORT, data__report=report.pk)
    ).order_by("created_at", "pk")


def open_reports_on(report: FediReport) -> int:
    """How many other open reports are about the account ``report`` is about."""
    if not report.account:
        return 0
    return (
        FediReport.objects.filter(account=report.account, resolved_at__isnull=True)
        .exclude(pk=report.pk)
        .count()
    )


ANSWER_ANCHOR = re.compile(r"^reply-(\d+)$")


def located(address: str) -> tuple[str, str] | None:
    """Return the account an address someone pasted is about, and the post it names, if any.

    ``(account, note_id)``, with ``note_id`` empty for an address that names an
    account, a list without a post, or nothing more; ``None`` for an address
    this server holds nothing at, or nothing anybody may read: whoever sends a
    notice is answered as a visitor would be, so the form tells nobody what is
    kept to followers. Pages of this server are read by their route, others'
    addresses by what was received from them.
    """
    spellings = address_spellings(address)
    ours = [spelling for spelling in spellings if is_local_iri(spelling)]
    anchor = ANSWER_ANCHOR.match(urlsplit(address).fragment or "")
    if ours and anchor:
        # An answer is read at an anchor on the page of what it answers here,
        # and only here: the anchor names it, whatever the page is.
        reply = (
            FediReply.objects.readable_by(None)
            .filter(pk=int(anchor[1]), deleted_at__isnull=True)
            .first()
        )
        return (reply.author_actor_id, reply.ap_id) if reply is not None else None
    if ours:
        paths = dict.fromkeys(urlsplit(spelling).path for spelling in ours)
        found = next(filter(None, (_located_here(path) for path in paths)), None)
    else:
        found = _located_elsewhere(spellings)
    if found and found[1] and known_post(found[1], reader=None) is None:
        return None
    return found


def _post(account: str, note_id: str) -> tuple[str, str]:
    """``account`` and ``note_id`` as the post's server spelled it, which is what is sent on."""
    post = held_post(note_id) if note_id else None
    return account, (minted_id(post, note_id) if post is not None else note_id)


def _located_here(path: str) -> tuple[str, str] | None:
    try:
        route = resolve(path)
    except Resolver404:
        return None
    asked = route.kwargs
    if route.url_name == "note_object":
        note_id = normalize_ap_id(absolute_url(path))
        row = (
            FediActivity.objects.filter(
                object_id=note_id, type__in=("Create", "Update"), deleted_at__isnull=True
            )
            .values_list("actor__actor_id", "object_id")
            .first()
        )
        return _post(*row) if row else None
    if route.url_name == "activity":
        # A post's own publication, never a boost of somebody else's post.
        row = (
            FediActivity.objects.filter(
                ap_id=absolute_url(path),
                type__in=("Create", "Update"),
                deleted_at__isnull=True,
            )
            .values_list("actor__actor_id", "object_id")
            .first()
        )
        return _post(*row) if row else None
    if route.url_name in ("actor", "user_profile_legacy"):
        actor = (
            FediActor.objects.filter(user__username__iexact=asked["username"])
            .values_list("actor_id", flat=True)
            .first()
        )
        return (actor, "") if actor else None
    if route.url_name == "list_detail":
        shown = (
            List.objects.filter(pk=asked["list_id"], visibility__in=OPEN_VISIBILITIES)
            .select_related("activity")
            .first()
        )
        actor = FediActor.objects.filter(user_id=shown.owner_id).first() if shown else None
        if actor is None:
            return None
        return _post(actor.actor_id, shown.activity.object_id if shown.activity else "")
    if route.url_name == "remote_note":
        row = (
            FediRemoteActivity.objects.filter(pk=asked["activity_id"])
            .values_list("remote_actor_id", "object_id")
            .first()
        )
        return _post(*row) if row else None
    if route.url_name in ("remote_profile", "remote_list"):
        remote = FediRemoteActor.objects.filter(
            host__iexact=asked["actor_host"], username__iexact=asked["username"]
        ).first()
        if remote is None:
            return None
        if route.url_name == "remote_list":
            shown = FediRemoteList.objects.filter(
                pk=asked["remote_list_id"], remote_actor=remote
            ).first()
            return _post(remote.id, shown.note_id) if shown else None
        return remote.id, ""
    return None


def _located_elsewhere(spellings: list[str]) -> tuple[str, str] | None:
    normal = {normalize_ap_id(spelling) for spelling in spellings}
    peers = FediRemoteActivity.objects.exclude(object_id="").filter(type__in=("Create", "Update"))
    post = (
        peers.filter(Q(object_id__in=normal) | Q(ap_id__in=spellings))
        .values_list("remote_actor_id", "object_id")
        .first()
        # The address a browser shows for a peer's post is often its page, not its id.
        or peers.filter(payload__object__url__in=spellings)
        .order_by("-created_at")
        .values_list("remote_actor_id", "object_id")
        .first()
    )
    if post:
        return _post(*post)
    answer = (
        FediReply.objects.filter(ap_id__in=normal, deleted_at__isnull=True)
        .values_list("author_actor_id", "ap_id")
        .first()
    )
    if answer:
        return _post(*answer)
    remote_list = (
        FediRemoteList.objects.filter(
            Q(note_id__in=normal) | Q(list_id__in=spellings) | Q(href__in=spellings)
        )
        .values_list("remote_actor_id", "note_id")
        .first()
    )
    if remote_list:
        return _post(*remote_list)
    account = (
        FediRemoteActor.objects.filter(Q(id__in=spellings) | Q(profile_url__in=spellings))
        .values_list("id", flat=True)
        .first()
    )
    return (account, "") if account else None
