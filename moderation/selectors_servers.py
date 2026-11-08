"""What the servers pages read: the servers this one knows, their blocks and their figures."""

from django.db.models import Count, IntegerField, OuterRef, Q, Subquery, Value
from django.db.models.functions import Coalesce

from fedi.models import (
    FediDomainBlock,
    FediFollower,
    FediFollowing,
    FediRemoteActivity,
    FediRemoteActor,
    FediReply,
    FediReport,
    FediServer,
)

from .models import ModerationAction

SERVER_STATES = ("blocked", "failing", "paused")


def _under_any(domains, field: str) -> Q:
    """Match the rows whose ``field`` is one of ``domains`` or a server under one."""
    matched = Q(pk__in=[])
    for domain in domains:
        matched |= Q(**{field: domain}) | Q(**{f"{field}__endswith": f".{domain}"})
    return matched


def server_list(*, state: str = "", words: str = ""):
    """Return the servers this one knows, most accounts first, each with ``accounts``."""
    servers = FediServer.objects.all()
    if state == "blocked":
        servers = servers.filter(
            _under_any(FediDomainBlock.objects.values_list("domain", flat=True), "host")
        )
    elif state == "failing":
        servers = servers.exclude(failure_days=[])
    elif state == "paused":
        servers = servers.exclude(delivery_paused_at=None)
    if words:
        servers = servers.filter(Q(host__icontains=words) | Q(software__icontains=words))
    accounts = (
        FediRemoteActor.objects.filter(server=OuterRef("host"))
        .order_by()
        .values("server")
        .annotate(n=Count("pk"))
        .values("n")
    )
    return servers.annotate(
        accounts=Coalesce(Subquery(accounts, output_field=IntegerField()), Value(0))
    ).order_by("-accounts", "host")


def blocks_covering(host: str) -> list[FediDomainBlock]:
    """Every block that reaches ``host``: its own and its parent domains', nearest first.

    The nearest one that suspends or limits is the one whose severity applies;
    any of them may refuse its reports.
    """
    names, name = [], host
    while name:
        names.append(name)
        name = name.partition(".")[2]
    found = {block.domain: block for block in FediDomainBlock.objects.filter(domain__in=names)}
    return [found[name] for name in names if name in found]


def server_figures(hosts: list[str]) -> dict:
    """How much of ``hosts`` this server holds, and how far it is tied to them."""
    accounts = FediRemoteActor.objects.filter(server__in=hosts)
    ids = accounts.values("id")
    return {
        "accounts": accounts.count(),
        "followed_by_members": FediFollowing.objects.filter(remote_actor_id__in=ids).count(),
        "following_members": FediFollower.objects.filter(remote_actor_id__in=ids).count(),
        "posts": FediRemoteActivity.objects.filter(remote_actor__server__in=hosts).count(),
        "answers": FediReply.objects.filter(
            author_server__in=hosts, deleted_at__isnull=True
        ).count(),
        # By address, as the queue narrows: a report outlives the account's row.
        "reports_about": FediReport.objects.filter(_starting(hosts, "account")).count(),
        "reports_from": FediReport.objects.filter(_starting(hosts, "sent_by")).count(),
    }


def _starting(hosts: list[str], field: str) -> Q:
    matched = Q(pk__in=[])
    for host in hosts:
        matched |= Q(**{f"{field}__istartswith": f"https://{host}/"})
    return matched


def server_history(host: str, domains=()):
    """What the staff did about ``host``, and about the domains blocked over it, oldest first."""
    refs = [f"server:{host}", f"domain:{host}", *(f"domain:{domain}" for domain in domains)]
    return ModerationAction.objects.filter(target_ref__in=refs).order_by("created_at", "pk")


def moderated_servers():
    """The servers the About page names: suspended or limited, never only refused reports."""
    return FediDomainBlock.objects.exclude(severity=FediDomainBlock.Severity.NOOP).order_by(
        "domain"
    )
