"""The archive of a member's data: everything here that is theirs, in files they can read.

One zip. Readable JSON for each part of what they keep, their ActivityPub outbox as
other servers read it, and Letterboxd CSV files to take their films elsewhere.

What is left out is as much of the design as what is put in. Nothing that lets someone
act as the member or reach their devices (the password's hash, sessions, second-step
devices and codes, the account's private key, push subscriptions, a media server's
secrets and addresses), nothing that names where they connected from, nothing the
moderators wrote for themselves (notes, reports about the member, who decided), and no
raw message another server sent. This module lives in the project package because it
reads every app, which no app may do.
"""

from __future__ import annotations

import json
import zipfile
from datetime import datetime
from typing import IO

from django.conf import settings
from django.core.serializers.json import DjangoJSONEncoder
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone, translation

from connections.models import MediaServerConnection
from fedi.models import (
    FediActivity,
    FediBlocking,
    FediFollower,
    FediFollowing,
    FediMute,
    FediReaction,
    FediReply,
    FediReport,
)
from fedi.services.notes import as_first_sight
from fedi.utils import absolute_url
from imports.models import ImportJob
from lists.models import List, ListMember
from moderation.models import AccountDecision
from movies.models import Watched, Watchlist
from notifications.selectors import PUSH_SWITCH_FIELDS
from recap.models import Recap
from tv.models import TvProgress, TvWatch, TvWatchlist, TvWatchSession
from users.models import EXPORT_KEPT_FOR, UserProfile

from .export_letterboxd import letterboxd_files
from .viewing_dates import OLDEST_FIRST

PROFILE_FIELDS = ("display_name", "summary", "website", "gravatar_slug", "avatar_url")
SETTINGS_FIELDS = (
    "language",
    "country",
    "appearance",
    "default_visibility",
    "approves_followers",
    "fedi_enabled",
    "fedi_discoverable",
    "fedi_watchlist",
    "fedi_watched",
    "fedi_rating_review",
    "progress_includes_specials",
    "hides_spoilers",
    "feed_shows_own_posts",
    *PUSH_SWITCH_FIELDS,
)
# What of a media server a member is told of: never its address, its pairing or a secret.
CONNECTION_FIELDS = (
    "service",
    "label",
    "remote_user_name",
    "record_plays",
    "record_marks",
    "record_ratings",
    "record_favourites",
    "created_at",
)
IMPORT_FIELDS = ("source", "state", "filename", "total", "stats", "created_at")
DECISION_FIELDS = ("kind", "reason", "rules", "ends_at", "created_at", "entry", "overturned_at")
# The member's words, and how the moderators answered; not who answered.
APPEAL_FIELDS = ("text", "state", "created_at", "answered_at", "answer")
REPORT_FIELDS = ("category", "created_at", "outcome", "comment")


def write_archive(user, fileobj: IO[bytes], *, now: datetime | None = None) -> None:
    """Write ``user``'s archive as a zip into ``fileobj``."""
    now = now or timezone.now()
    actor = getattr(user, "fediactor", None)
    files = {
        "account.json": account(user, actor, now),
        "films.json": films(user),
        "series.json": series(user),
        "lists.json": lists(user),
        "recaps.json": recaps(user),
        "social.json": social(actor),
        "interactions.json": interactions(actor),
        "connections.json": connections(user),
        "moderation.json": moderation(user),
        "outbox.json": outbox(user, actor),
    }
    with zipfile.ZipFile(fileobj, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("README.txt", readme(user, now))
        for name, content in files.items():
            archive.writestr(name, _json(content))
        for name, text in letterboxd_files(user).items():
            archive.writestr(name, text)


def _json(content) -> str:
    return json.dumps(content, cls=DjangoJSONEncoder, ensure_ascii=False, indent=2) + "\n"


def readme(user, now: datetime) -> str:
    """Say what each file holds, in the member's language."""
    profile = UserProfile.objects.filter(user=user).first()
    language = (profile.language if profile else "") or settings.LANGUAGE_CODE
    context = {
        "username": user.get_username(),
        "server": settings.ACTIVITYPUB_DOMAIN.removeprefix("https://"),
        "made_on": timezone.localtime(now).date().isoformat(),
        "kept_days": EXPORT_KEPT_FOR.days,
    }
    with translation.override(language):
        return render_to_string("moviebuff/export_readme.txt", context).strip() + "\n"


def account(user, actor, now: datetime) -> dict:
    profile = UserProfile.objects.filter(user=user).first()
    return {
        "exported_at": now,
        "username": user.get_username(),
        "email": user.email,
        "date_joined": user.date_joined,
        "activitypub_id": actor.actor_id if actor else None,
        "terms_accepted_at": profile.terms_accepted_at if profile else None,
        "profile": {name: getattr(profile, name, "") for name in PROFILE_FIELDS},
        "settings": {name: getattr(profile, name, None) for name in SETTINGS_FIELDS},
    }


def _movie(movie) -> dict:
    return {
        "title": movie.title,
        "year": movie.release_date.year if movie.release_date else None,
        "tmdb_id": movie.tmdb_id,
        "imdb_id": movie.imdb_id or None,
    }


def _show(show) -> dict:
    return {
        "title": show.title,
        "year": show.first_air_date.year if show.first_air_date else None,
        "tmdb_id": show.tmdb_id,
    }


def _subject(row) -> dict:
    """Name the show, season or episode a row of the series tables is about."""
    episode = getattr(row, "episode", None)
    season = episode.season if episode else row.season
    show = season.show if season else row.show
    subject = {"level": row.level, "show": _show(show)}
    if season:
        subject["season"] = season.season_number
    if episode:
        subject["episode"] = episode.episode_number
        subject["episode_title"] = episode.name
    return subject


def films(user) -> dict:
    viewings = Watched.all_viewings.filter(user=user).select_related("movie")
    watchlist = Watchlist.objects.filter(user=user).select_related("movie")
    return {
        "viewings": [
            {
                "film": _movie(row.movie),
                "watched_date": row.watched_date,
                "watched_precision": row.watched_precision,
                "rating": row.rating,
                "review": row.review,
                "visibility": row.visibility,
                "source": row.source,
                "note": row.ap_object_id or None,
                "logged_at": row.created_at,
                "removed_at": row.removed_at,
            }
            for row in viewings.order_by(*OLDEST_FIRST)
        ],
        "watchlist": [
            {
                "film": _movie(row.movie),
                "added_at": row.added_date,
                "visibility": row.visibility,
                "note": row.ap_object_id or None,
                "removed_at": row.removed_at,
            }
            for row in watchlist.order_by("added_date", "pk")
        ],
    }


def series(user) -> dict:
    viewings = TvWatch.all_viewings.filter(user=user).select_related(
        "show", "season__show", "episode__season__show"
    )
    watchlist = TvWatchlist.objects.filter(user=user).select_related("show", "season__show")
    standings = TvProgress.objects.filter(user=user, derived=False).select_related(
        "show", "season__show"
    )
    sessions = TvWatchSession.objects.filter(user=user).select_related("series")
    return {
        "viewings": [
            {
                **_subject(row),
                "watched_date": row.watched_date,
                "watched_precision": row.watched_precision,
                "rating": row.rating,
                "review": row.review,
                "spoiler": row.spoiler,
                "visibility": row.visibility,
                "source": row.source,
                "note": row.ap_object_id or None,
                "logged_at": row.created_at,
                "removed_at": row.removed_at,
            }
            for row in viewings.order_by(*OLDEST_FIRST)
        ],
        "watchlist": [
            {
                **_subject(row),
                "added_at": row.added_date,
                "visibility": row.visibility,
                "removed_at": row.removed_at,
            }
            for row in watchlist.order_by("added_date", "pk")
        ],
        # What the member set by hand: a standing counted from their viewings is theirs
        # already, in the viewings.
        "standings": [
            {
                **_subject(row),
                "state": row.state,
                "visibility": row.visibility,
                "since": row.created_at,
                "updated_at": row.updated_at,
                "removed_at": row.removed_at,
            }
            for row in standings.order_by("created_at", "pk")
        ],
        "watch_sessions": [
            {
                "show": _show(row.series),
                "opened_at": row.opened_at,
                "last_tick_at": row.last_tick_at,
                "closed_at": row.closed_at,
                "visibility": row.visibility,
            }
            for row in sessions.order_by("opened_at", "pk")
        ],
    }


def recaps(user) -> list[dict]:
    return [
        {
            "year": recap.year,
            "counts": recap.audience,
            "link": absolute_url(recap.get_absolute_url()),
            "made_at": recap.made_at,
            "facts": recap.facts,
        }
        for recap in Recap.objects.filter(user=user).defer("card").order_by("year")
    ]


def lists(user) -> dict:
    owned = List.objects.filter(owner=user).prefetch_related(
        "entries__movie", "entries__show", "members__user"
    )
    shared = ListMember.objects.filter(user=user).select_related("list__owner")
    return {
        "owned": [
            {
                "title": row.title,
                "description": row.description,
                "visibility": row.visibility,
                "created_at": row.created_at,
                "updated_at": row.updated_at,
                "entries": [
                    {
                        "position": entry.position,
                        "film": _movie(entry.movie) if entry.movie else None,
                        "series": _show(entry.show) if entry.show else None,
                        "note": entry.note,
                        "added_at": entry.added_at,
                    }
                    for entry in row.entries.all()
                ],
                "shared_with": [
                    {"username": member.user.get_username(), "role": member.role}
                    for member in row.members.all()
                ],
            }
            for row in owned
        ],
        "shared_with_me": [
            {
                "title": member.list.title,
                "owner": member.list.owner.get_username(),
                "role": member.role,
                "shared_at": member.added_at,
            }
            for member in shared
        ],
    }


def _addresses(rows, *fields) -> list[dict]:
    return list(rows.values("remote_actor_id", *fields, "created_at"))


def social(actor) -> dict:
    """Who the member follows, who follows them, whom they blocked and muted.

    Other accounts are named by their address and nothing more: it is what the network
    itself shows of them.
    """
    if actor is None:
        return {"following": [], "followers": [], "blocking": [], "muting": []}
    return {
        "following": _addresses(FediFollowing.objects.filter(actor=actor), "state"),
        "followers": _addresses(FediFollower.objects.filter(actor=actor), "state"),
        "blocking": _addresses(FediBlocking.objects.filter(actor=actor)),
        "muting": _addresses(FediMute.objects.filter(actor=actor)),
    }


def interactions(actor) -> dict:
    """The likes and boosts the member put on posts, and the answers they wrote."""
    if actor is None:
        return {"reactions": [], "answers": []}
    reactions = FediReaction.objects.filter(actor=actor)
    answers = FediReply.objects.filter(author_actor_id=actor.actor_id, deleted_at__isnull=True)
    return {
        "reactions": [
            {"kind": row["kind"], "post": row["object_id"], "created_at": row["created_at"]}
            for row in reactions.values("kind", "object_id", "created_at")
        ],
        "answers": list(
            answers.order_by("published").values(
                "ap_id",
                "in_reply_to",
                "parent_note_id",
                "published",
                "updated_remote",
                "audience",
                "content_html",
            )
        ),
    }


def connections(user) -> dict:
    servers = MediaServerConnection.objects.filter(user=user).order_by("created_at")
    imports = ImportJob.objects.filter(user=user).order_by("created_at")
    return {
        "media_servers": list(servers.values(*CONNECTION_FIELDS)),
        "imports": list(imports.values(*IMPORT_FIELDS)),
    }


def moderation(user) -> dict:
    """What the moderators decided about the member, and the reports the member made."""
    decisions = AccountDecision.objects.filter(member=user).select_related("appeal")
    reports = FediReport.objects.filter(reporter=user)
    return {
        "decisions": [
            {
                **{name: getattr(row, name) for name in DECISION_FIELDS},
                "appeal": _appeal(row),
            }
            for row in decisions.order_by("created_at", "pk")
        ],
        "reports_filed": list(reports.order_by("created_at").values(*REPORT_FIELDS)),
    }


def _appeal(decision) -> dict | None:
    appeal = getattr(decision, "appeal", None)
    return {name: getattr(appeal, name) for name in APPEAL_FIELDS} if appeal else None


def outbox(user, actor) -> dict:
    """The member's own activities, as their outbox serves them to a server that may read all.

    Every audience, since these are the member's own: a note kept to their followers is
    in it, which no other server may read in the real one.
    """
    url = absolute_url(reverse("outbox", args=[user.get_username()]))
    activities = FediActivity.objects.none()
    if actor is not None:
        activities = FediActivity.objects.filter(
            actor=actor, type__in=("Create", "Update"), deleted_at__isnull=True
        ).order_by("-created_at", "-pk")
    items = [as_first_sight(payload) for payload in activities.values_list("payload", flat=True)]
    return {
        "@context": ["https://www.w3.org/ns/activitystreams"],
        "id": url,
        "type": "OrderedCollection",
        "totalItems": len(items),
        "orderedItems": items,
    }
