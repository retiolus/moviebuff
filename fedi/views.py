from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse, Http404, HttpResponse, StreamingHttpResponse
from django.urls import reverse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from django.core.cache import cache
from django.shortcuts import get_object_or_404, render, redirect
from django.core.paginator import Paginator
from django.utils.safestring import mark_safe
from django.utils.timesince import timesince
from django.utils.html import format_html
from django.utils.dateparse import parse_datetime
from django.utils.encoding import iri_to_uri
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils import timezone
from urllib.parse import urlparse
from math import ceil
from datetime import timedelta
import json
import re
import time
import uuid
import logging
import mimetypes
from django.db.models import Count
from django.db import transaction
from .models import (
    FediFollower,
    FediFollowing,
    FediActivity,
    FediReply,
    FediRemoteState,
    FediLike,
    FediShare,
    FediRemoteActor,
    FediRemoteActivity,
    FediDelivery,
    FediInboxActivity,
)
from users.models import get_or_create_profile
from movies.models import Movie
from connectors.tmdb_connector import TMDbConnector
from .utils import (
    HttpSignatureError,
    absolute_url,
    verify_http_signature,
    fetch_actor,
    is_moviebuff_actor,
    is_moviebuff_host,
    ap_actor,
    same_host_path,
    normalize_ap_id,
    ensure_movie,
    sanitize_remote_html,
    save_activity,
)
from .utils_remote import (
    local_movie_id,
    local_movie_id_in,
    localize_movie_links,
    parse_remote_movie_activity,
)
from .tasks import (
    _queue,
    backfill_posts,
    deliver_activity,
    process_inbox_activity,
    sync_remote_actor_task,
)
from .services.remote_sync import sync_is_due
from .utils_actor import canonicalize_local_actor
from fedi.selectors import (
    FOLLOW_LIST_PAGE_SIZE,
    FOLLOWERS,
    FOLLOWING,
    follow_counts,
    follow_panel,
    follow_rows,
    relations_of,
)
from fedi.swr import schedule_revalidation
from fedi.sse import event_stream
from fedi.actors.services import create_following, delete_following
from fedi.services.webfinger import discover_actor
from moviebuff.logs import log_evt
from django.contrib import messages
from django.utils.translation import gettext as _

PAGE_SIZE = 10
TIMELINE_PAGE_SIZE = 20


def _wants_activitypub(request):
    """Return ``True`` if the client requests an ActivityStreams representation.

    See ActivityPub §3.2 "Retrieving objects": servers MUST serve the
    ActivityStreams object representation when the ``Accept`` header contains
    ``application/ld+json; profile="https://www.w3.org/ns/activitystreams"`` and
    SHOULD also do so for ``application/activity+json``.
    """
    accept = request.META.get("HTTP_ACCEPT", "")
    for media_range in accept.split(","):
        parts = [p.strip() for p in media_range.split(";")]
        if not parts:
            continue
        mtype = parts[0]
        params = {}
        for param in parts[1:]:
            if "=" in param:
                k, v = param.split("=", 1)
                params[k.strip()] = v.strip().strip('"')
        if mtype == "application/activity+json":
            return True
        if (
            mtype == "application/ld+json"
            and params.get("profile") == "https://www.w3.org/ns/activitystreams"
        ):
            return True
    return False


def _is_activitypub_content_type(request) -> bool:
    """Return True if request is sent with an ActivityPub content type."""
    if request.content_type == "application/activity+json":
        return True
    if request.content_type == "application/ld+json":
        profile = request.content_params.get("profile")
        if profile == "https://www.w3.org/ns/activitystreams":
            return True
    return False


def _movie_id_from_links(obj: dict) -> int | None:
    """Return the film a note links to, when this server is the one serving it."""
    return local_movie_id_in(obj.get("content")) or local_movie_id(obj.get("url"))


def _movie_page(movie) -> str:
    """Return the path of this server's page for ``movie``."""
    return reverse("movie_details", args=[movie.id]) if movie else ""


def _build_tags(obj: dict) -> list[str]:
    """Return tags based on the custom ``movie`` extension.

    ActivityStreams 2.0 Core §3.3 permits extending objects with
    application-specific properties. MovieBuff interprets these extensions
    as tags such as ``Watched`` or ``Watchlist`` to classify activities.
    """

    tags = ["Movie"]
    content = (obj.get("content") or "").lower()
    if "watchlist" in content:
        tags.append("Watchlist")
    if "watched" in content:
        tags.append("Watched")
    if obj.get("rating") is not None:
        tags.append("Rated")
    if obj.get("review"):
        tags.append("Review")
    return tags


def _tags_from_parsed(parsed: dict) -> list[str]:
    """Return tags derived from :func:`parse_remote_movie_activity` data."""

    tags = ["Movie"]
    activity_type = parsed.get("type")
    if activity_type == "Watched":
        tags.append("Watched")
    elif activity_type == "AddedToWatchList":
        tags.append("Watchlist")
    if parsed.get("rating") is not None:
        tags.append("Rated")
    if parsed.get("review"):
        tags.append("Review")
    return tags


def _sanitize_html(html: str) -> str:
    return sanitize_remote_html(html)


def _attachment_url(obj: dict) -> str:
    """Return the first attachment URL from an ActivityPub object."""
    attachments = obj.get("attachment")
    if isinstance(attachments, list) and attachments:
        first = attachments[0]
        if isinstance(first, dict):
            return first.get("url", "")
    return ""


def _find_activity_by_note_id(note_id: str | None) -> FediActivity | None:
    """Return the latest non-deleted activity for a given Note ID."""
    if not note_id:
        return None
    note_id = normalize_ap_id(note_id)
    return (
        FediActivity.objects.filter(
            deleted_at__isnull=True, payload__object__id=note_id
        )
        .order_by("-created_at")
        .first()
    )


def _actor_brief(actor: dict) -> dict:
    """Extract minimal actor information for storage in ``FediReply``."""
    icon = actor.get("icon")
    if isinstance(icon, dict):
        icon_url = icon.get("url", "")
    else:
        icon_url = ""
    username = actor.get("preferredUsername", "")
    display_name = actor.get("name", "") or username
    return {
        "author_actor_id": actor.get("id", ""),
        "author_display_name": display_name,
        "author_username": username,
        "author_avatar_url": icon_url,
        "author_profile_url": actor.get("url", actor.get("id", "")),
    }


def _extract_delete_target_id(obj) -> str:
    """Accepte toutes les formes de Delete:
    - object: "https://remote/objects/123"
    - object: {"id":"https://remote/objects/123", "type":"Note"|"Tombstone"|...}
    - object: {"object":"https://remote/objects/123"}  # certains serveurs
    - object: {"atomUri":"https://remote/objects/123"}  # ex: Mastodon Tombstone
    """
    if isinstance(obj, str):
        return normalize_ap_id(obj)
    if isinstance(obj, dict):
        return normalize_ap_id(
            obj.get("atomUri") or obj.get("id") or obj.get("object") or ""
        )
    return ""


def _ensure_movie_from_note(obj: dict) -> Movie | None:
    """Ensure local ``Movie`` exists for a custom ``movie`` property and return it.

    ActivityStreams 2.0 Core §3.3 allows objects to be extended with
    non-standard properties such as ``movie``. MovieBuff uses ``tmdb_id`` and
    ``imdb_id`` from this extension to populate its database.
    """
    movie_obj = obj.get("movie")
    if not isinstance(movie_obj, dict):
        return None
    tmdb_id = movie_obj.get("tmdb_id")
    imdb_id = movie_obj.get("imdb_id")
    if tmdb_id is None and not imdb_id:
        return None
    # Leave the release date unset rather than inventing one: a placeholder here
    # is indistinguishable from real data, and the enrichment below only fills
    # fields that are still empty.
    movie = ensure_movie(
        tmdb_id=tmdb_id,
        imdb_id=imdb_id,
        title="",
        overview="",
        tmdb_poster_path="",
    )
    # Without a TMDb identifier we cannot enrich metadata, but we still return
    # the ensured ``Movie`` instance.
    if not movie.tmdb_id:
        return movie
    if movie.title and movie.overview and movie.release_date and movie.tmdb_poster_path:
        return movie
    try:
        connector = TMDbConnector(api_key=settings.TMDB_API_KEY)
        data = connector.get_movie_details(movie.tmdb_id)
    except Exception:
        return movie
    mapping = {
        "title": "title",
        "overview": "overview",
        "release_date": "release_date",
        "original_language": "original_language",
        "budget": "budget",
        "runtime": "runtime",
        "vote_average": "tmdb_vote_average",
        "vote_count": "tmdb_vote_count",
        "imdb_id": "imdb_id",
        "poster_path": "tmdb_poster_path",
    }
    fields = []
    for src, dest in mapping.items():
        value = data.get(src)
        if value and not getattr(movie, dest):
            setattr(movie, dest, value)
            fields.append(dest)
    if fields:
        movie.save(update_fields=fields)
        # TMDB values arrive as strings and floats; reload so callers get them
        # with the types the model declares.
        movie.refresh_from_db()
    return movie


def render_timeline(request, user):
    actor = getattr(user, "fediactor", None)
    include_followers = request.user.is_authenticated and request.user == user
    qs = (
        actor.activities.filter(
            type__in=["Create", "Update"],
            payload__object__type="Note",
            deleted_at__isnull=True,
        )
        if actor
        else FediActivity.objects.none()
    )
    if not include_followers:
        qs = qs.filter(visibility="public")
    qs = qs.order_by("-created_at").values("id", "payload", "created_at", "visibility")
    deduped = []
    seen = set()
    for act in qs:
        obj = act["payload"].get("object", {})
        obj_id = obj.get("id")
        if not obj_id or obj_id in seen:
            continue
        seen.add(obj_id)
        deduped.append(act)
    paginator = Paginator(deduped, TIMELINE_PAGE_SIZE)
    page_obj = paginator.get_page(request.GET.get("page"))
    movie_ids = []
    note_ids = []
    note_movies: dict[str, int] = {}
    for act in page_obj.object_list:
        obj = act["payload"].get("object", {})
        movie = _ensure_movie_from_note(obj)
        if movie:
            movie_ids.append(movie.id)
            note_movies[obj.get("id", "")] = movie.id
        else:
            mid = _movie_id_from_links(obj)
            if mid:
                movie_ids.append(mid)
                note_movies[obj.get("id", "")] = mid
        note_id = obj.get("id")
        if note_id:
            note_ids.append(note_id)
    movies = Movie.objects.in_bulk(movie_ids)
    reply_counts = {
        r["parent_note_id"]: r["c"]
        for r in FediReply.objects.filter(
            parent_note_id__in=note_ids, deleted_at__isnull=True
        )
        .values("parent_note_id")
        .annotate(c=Count("id"))
    }
    activities = []
    for act in page_obj.object_list:
        obj = act["payload"].get("object", {})
        url = obj.get("url")
        mid = note_movies.get(obj.get("id"))
        movie = movies.get(mid) if mid else None
        movie_page = _movie_page(movie)
        title = movie.title if movie else obj.get("content", "")
        year = (
            movie.release_date.year if movie and movie.release_date else None
        )
        attachment_url = _attachment_url(obj)
        poster = movie.poster_url_small if movie else attachment_url
        content = _sanitize_html(obj.get("content", ""))
        rating = obj.get("rating")
        review = obj.get("review")
        parts = [content] if content else []
        if rating is not None:
            parts.append(f"Rated {rating}/5")
        if review:
            parts.append(f"<p>{_sanitize_html(review)}</p>")
        content = localize_movie_links("<br>".join([p for p in parts if p]), movie_page)
        tags = _build_tags(obj)
        created = act["created_at"]
        note_id = obj.get("id")
        replies = reply_counts.get(note_id, 0)
        meta = format_html(
            '<time datetime="{}" title="{}">{} ago</time> • <a href="{}">Permalink</a> • <a href="{}">{} replies</a> • {}',
            created.isoformat(),
            created.strftime("%Y-%m-%d %H:%M"),
            timesince(created),
            note_id,
            note_id,
            replies,
            act["visibility"].capitalize(),
        )
        headline_text = f"{title} ({year})" if year else title
        activities.append(
            {
                "headline_text": headline_text,
                "headline_href": movie_page or url,
                "thumb_url": poster,
                "body_html": mark_safe(content),
                "tags": tags,
                "meta": meta,
                "note_id": note_id,
            }
        )
    actor_url = absolute_url(reverse("actor", args=[user.username]))
    context = {
        "profile_user": user,
        "activities": activities,
        "page_obj": page_obj,
        "actor_url": actor_url,
    }
    response = render(request, "fedi/timeline.html", context)
    response["Vary"] = "Accept"
    return response


def subscribed_timeline(request):
    if not request.user.is_authenticated:
        return redirect("login")
    actor = request.user.fediactor
    following_ids = list(
        actor.following.filter(state=FediFollowing.ACCEPTED).values_list(
            "remote_actor_id", flat=True
        )
    )
    local_qs = (
        FediActivity.objects.filter(
            actor__actor_id__in=following_ids,
            type__in=["Create", "Update"],
            payload__object__type="Note",
            deleted_at__isnull=True,
            visibility__in=["public", "followers"],
        )
        .order_by("-created_at")
        .values(
            "id",
            "payload",
            "created_at",
            "visibility",
            "actor__user__username",
            "actor__actor_id",
        )
    )
    remote_qs = (
        FediRemoteActivity.objects.filter(
            remote_actor_id__in=following_ids,
            type__in=["Create", "Update"],
            payload__object__type="Note",
        )
        .order_by("-created_at")
        .values(
            "id",
            "payload",
            "created_at",
            "remote_actor__username",
            "remote_actor__display_name",
            "remote_actor__id",
        )
    )
    combined = list(local_qs) + list(remote_qs)
    for act in combined:
        act.setdefault("visibility", "public")
    combined.sort(key=lambda a: a["created_at"], reverse=True)
    deduped = []
    seen = set()
    for act in combined:
        obj = act["payload"].get("object", {})
        obj_id = obj.get("id")
        if not obj_id or obj_id in seen:
            continue
        seen.add(obj_id)
        act["parsed"] = parse_remote_movie_activity(act["payload"])
        deduped.append(act)
    paginator = Paginator(deduped, TIMELINE_PAGE_SIZE)
    page_obj = paginator.get_page(request.GET.get("page"))
    movie_ids = []
    note_ids = []
    note_movies: dict[str, int] = {}
    for act in page_obj.object_list:
        obj = act["payload"].get("object", {})
        movie = _ensure_movie_from_note(obj)
        if movie:
            movie_ids.append(movie.id)
            note_movies[obj.get("id", "")] = movie.id
        else:
            mid = _movie_id_from_links(obj)
            if mid:
                movie_ids.append(mid)
                note_movies[obj.get("id", "")] = mid
        note_id = obj.get("id")
        if note_id:
            note_ids.append(note_id)
    movies = Movie.objects.in_bulk(movie_ids)
    reply_counts = {
        r["parent_note_id"]: r["c"]
        for r in FediReply.objects.filter(
            parent_note_id__in=note_ids, deleted_at__isnull=True
        )
        .values("parent_note_id")
        .annotate(c=Count("id"))
    }
    activities = []
    for act in page_obj.object_list:
        obj = act["payload"].get("object", {})
        url = obj.get("url")
        mid = note_movies.get(obj.get("id"))
        movie = movies.get(mid) if mid else None
        movie_page = _movie_page(movie)
        title = movie.title if movie else obj.get("content", "")
        year = movie.release_date.year if movie and movie.release_date else None
        attachment_url = _attachment_url(obj)
        poster = movie.poster_url_small if movie else attachment_url
        parsed = act.get("parsed")
        content = _sanitize_html(obj.get("content", ""))
        rating = parsed.get("rating") if parsed else obj.get("rating")
        review = parsed.get("review") if parsed else obj.get("review")
        parts = [content] if content else []
        if rating is not None:
            parts.append(f"Rated {rating}/5")
        if review:
            parts.append(f"<p>{_sanitize_html(review)}</p>")
        content = localize_movie_links("<br>".join([p for p in parts if p]), movie_page)
        tags = _tags_from_parsed(parsed) if parsed else _build_tags(obj)
        created = act["created_at"]
        note_id = obj.get("id")
        replies = reply_counts.get(note_id, 0)
        if "actor__user__username" in act:
            username = act["actor__user__username"]
            user_link = format_html(
                '<a href="{}">@{}</a>',
                reverse("actor", args=[username]),
                username,
            )
            visibility = act["visibility"].capitalize()
        else:
            username = act.get("remote_actor__username")
            actor_id = act.get("remote_actor__id")
            host = urlparse(actor_id).hostname or ""
            actor_url = reverse("remote_profile", args=[host, username])
            user_link = format_html('<a href="{}">@{}</a>', actor_url, username)
            visibility = "Public"
        meta = format_html(
            '{} • <time datetime="{}" title="{}">{} ago</time> • <a href="{}">Permalink</a> • <a href="{}">{} replies</a> • {}',
            user_link,
            created.isoformat(),
            created.strftime("%Y-%m-%d %H:%M"),
            timesince(created),
            note_id,
            note_id,
            replies,
            visibility,
        )
        headline_text = f"{title} ({year})" if year else title
        activities.append(
            {
                "headline_text": headline_text,
                "headline_href": movie_page or url,
                "thumb_url": poster,
                "body_html": mark_safe(content),
                "tags": tags,
                "meta": meta,
                "note_id": note_id,
            }
        )
    context = {"activities": activities, "page_obj": page_obj}
    response = render(request, "fedi/subscribed_timeline.html", context)
    response["Vary"] = "Accept"
    return response


def local_timeline(request):
    qs = (
        FediActivity.objects.filter(
            type__in=["Create", "Update"],
            payload__object__type="Note",
            deleted_at__isnull=True,
            visibility="public",
        )
        .order_by("-created_at")
        .values(
            "id",
            "payload",
            "created_at",
            "visibility",
            "actor__user__username",
        )
    )
    deduped = []
    seen = set()
    for act in qs:
        obj = act["payload"].get("object", {})
        obj_id = obj.get("id")
        if not obj_id or obj_id in seen:
            continue
        seen.add(obj_id)
        deduped.append(act)
    paginator = Paginator(deduped, TIMELINE_PAGE_SIZE)
    page_obj = paginator.get_page(request.GET.get("page"))
    movie_ids = []
    note_ids = []
    note_movies: dict[str, int] = {}
    for act in page_obj.object_list:
        obj = act["payload"].get("object", {})
        movie = _ensure_movie_from_note(obj)
        if movie:
            movie_ids.append(movie.id)
            note_movies[obj.get("id", "")] = movie.id
        else:
            mid = _movie_id_from_links(obj)
            if mid:
                movie_ids.append(mid)
                note_movies[obj.get("id", "")] = mid
        note_id = obj.get("id")
        if note_id:
            note_ids.append(note_id)
    movies = Movie.objects.in_bulk(movie_ids)
    reply_counts = {
        r["parent_note_id"]: r["c"]
        for r in FediReply.objects.filter(
            parent_note_id__in=note_ids, deleted_at__isnull=True
        )
        .values("parent_note_id")
        .annotate(c=Count("id"))
    }
    activities = []
    for act in page_obj.object_list:
        obj = act["payload"].get("object", {})
        url = obj.get("url")
        mid = note_movies.get(obj.get("id"))
        movie = movies.get(mid) if mid else None
        movie_page = _movie_page(movie)
        title = movie.title if movie else obj.get("content", "")
        year = movie.release_date.year if movie and movie.release_date else None
        attachment_url = _attachment_url(obj)
        poster = movie.poster_url_small if movie else attachment_url
        content = _sanitize_html(obj.get("content", ""))
        rating = obj.get("rating")
        review = obj.get("review")
        parts = [content] if content else []
        if rating is not None:
            parts.append(f"Rated {rating}/5")
        if review:
            parts.append(f"<p>{_sanitize_html(review)}</p>")
        content = localize_movie_links("<br>".join([p for p in parts if p]), movie_page)
        tags = _build_tags(obj)
        created = act["created_at"]
        note_id = obj.get("id")
        replies = reply_counts.get(note_id, 0)
        username = act["actor__user__username"]
        user_link = format_html(
            '<a href="{}">@{}</a>', reverse("actor", args=[username]), username
        )
        meta = format_html(
            '{} • <time datetime="{}" title="{}">{} ago</time> • <a href="{}">Permalink</a> • <a href="{}">{} replies</a> • {}',
            user_link,
            created.isoformat(),
            created.strftime("%Y-%m-%d %H:%M"),
            timesince(created),
            note_id,
            note_id,
            replies,
            act["visibility"].capitalize(),
        )
        headline_text = f"{title} ({year})" if year else title
        activities.append(
            {
                "headline_text": headline_text,
                "headline_href": movie_page or url,
                "thumb_url": poster,
                "body_html": mark_safe(content),
                "tags": tags,
                "meta": meta,
                "note_id": note_id,
            }
        )
    context = {"activities": activities, "page_obj": page_obj}
    response = render(request, "fedi/local_timeline.html", context)
    response["Vary"] = "Accept"
    return response


def remote_profile(request, actor_host, username):
    """Render a profile page for a remote ActivityPub actor.

    The actor is discovered using WebFinger (RFC7033 §3.1) and retrieved
    per ActivityPub §3.2. Data are cached in :class:`FediRemoteActor` and
    recent activities are displayed.
    """

    if not settings.ACTIVITYPUB_ENABLED:
        raise Http404

    actor_id, actor_data, display_name, avatar_url = discover_actor(
        username, actor_host
    )
    host = urlparse(actor_id).hostname or actor_host
    remote_actor, _ = FediRemoteActor.objects.update_or_create(
        id=actor_id,
        defaults={
            "username": username,
            "display_name": display_name or username,
            "avatar_url": avatar_url,
            "summary": _sanitize_html(actor_data.get("summary") or ""),
            "profile_url": _actor_profile_url(actor_data),
            "is_moviebuff": is_moviebuff_actor(actor_id, actor_data),
            "host": host,
        },
    )
    schedule_revalidation([(actor_id, FediRemoteState.ACTOR)])
    if sync_is_due(remote_actor):
        # Reading the outbox is a network walk; it never happens inline.
        _queue(sync_remote_actor_task, actor_id)

    tab = request.GET.get("tab", "activity")
    desired_tag = {"watched": "Watched", "watchlist": "Watchlist"}.get(tab)

    qs = (
        FediRemoteActivity.objects.filter(
            remote_actor=remote_actor,
            type__in=["Create", "Update"],
            payload__object__type="Note",
        )
        .order_by("-created_at")
        .values("payload", "created_at")
    )
    deduped = []
    seen = set()
    counts = {"activity": 0, "watched": 0, "watchlist": 0}
    for act in qs:
        obj = act["payload"].get("object", {})
        obj_id = obj.get("id")
        if not obj_id or obj_id in seen:
            continue
        seen.add(obj_id)
        parsed = parse_remote_movie_activity(act["payload"])
        tags = _tags_from_parsed(parsed) if parsed else _build_tags(obj)
        counts["activity"] += 1
        if "Watched" in tags:
            counts["watched"] += 1
        if "Watchlist" in tags:
            counts["watchlist"] += 1
        if desired_tag and desired_tag not in tags:
            continue
        act["tags"] = tags
        act["parsed"] = parsed
        deduped.append(act)

    paginator = Paginator(deduped, TIMELINE_PAGE_SIZE)
    page_obj = paginator.get_page(request.GET.get("page"))

    movie_ids = []
    note_ids = []
    note_movies: dict[str, int] = {}
    for act in page_obj.object_list:
        obj = act["payload"].get("object", {})
        movie = _ensure_movie_from_note(obj)
        if movie:
            movie_ids.append(movie.id)
            note_movies[obj.get("id", "")] = movie.id
        else:
            mid = _movie_id_from_links(obj)
            if mid:
                movie_ids.append(mid)
                note_movies[obj.get("id", "")] = mid
        note_id = obj.get("id")
        if note_id:
            note_ids.append(note_id)

    movies = Movie.objects.in_bulk(movie_ids)
    reply_counts = {
        r["parent_note_id"]: r["c"]
        for r in FediReply.objects.filter(
            parent_note_id__in=note_ids, deleted_at__isnull=True
        )
        .values("parent_note_id")
        .annotate(c=Count("id"))
    }

    activities = []
    for act in page_obj.object_list:
        obj = act["payload"].get("object", {})
        url = obj.get("url")
        mid = note_movies.get(obj.get("id"))
        movie = movies.get(mid) if mid else None
        movie_page = _movie_page(movie)
        title = movie.title if movie else obj.get("content", "")
        year = movie.release_date.year if movie and movie.release_date else None
        attachment_url = _attachment_url(obj)
        poster = movie.poster_url_small if movie else attachment_url
        parsed = act.get("parsed")
        content = _sanitize_html(obj.get("content", ""))
        rating = parsed.get("rating") if parsed else obj.get("rating")
        review = parsed.get("review") if parsed else obj.get("review")
        parts = [content] if content else []
        if rating is not None:
            parts.append(f"Rated {rating}/5")
        if review:
            parts.append(f"<p>{_sanitize_html(review)}</p>")
        content = localize_movie_links("<br>".join([p for p in parts if p]), movie_page)
        created = act["created_at"]
        note_id = obj.get("id")
        replies = reply_counts.get(note_id, 0)
        meta = format_html(
            '<time datetime="{}" title="{}">{} ago</time> • <a href="{}">Permalink</a> • <a href="{}">{} replies</a>',
            created.isoformat(),
            created.strftime("%Y-%m-%d %H:%M"),
            timesince(created),
            note_id,
            note_id,
            replies,
        )
        headline_text = f"{title} ({year})" if year else title
        activities.append(
            {
                "headline_text": headline_text,
                "headline_href": movie_page or url,
                "thumb_url": poster,
                "body_html": mark_safe(content),
                "tags": act["tags"],
                "meta": meta,
                "note_id": note_id,
            }
        )

    context = {
        "remote_actor": remote_actor,
        "summary_html": mark_safe(remote_actor.summary),
        "activities": activities,
        "page_obj": page_obj,
        "active_tab": tab,
        "counts": counts,
        "never_synced": remote_actor.is_moviebuff
        and remote_actor.last_synced_at is None,
        "follow": _remote_follow_panel(
            request, actor_host, username, actor_id=remote_actor.id
        ),
    }
    return render(request, "fedi/remote_profile.html", context)


def _local_follow_panel(request, target_user):
    """Return the follow button context for a local account."""
    target_actor = getattr(target_user, "fediactor", None)
    return follow_panel(
        request.user,
        getattr(target_actor, "actor_id", ""),
        follow_url=reverse("follow_user", args=[target_user.username]),
        unfollow_url=reverse("unfollow_user", args=[target_user.username]),
        state_url=reverse("follow_state_user", args=[target_user.username]),
        handle=f"@{target_user.username}",
    )


def _remote_follow_panel(request, actor_host, username, *, actor_id):
    """Return the follow button context for a remote account."""
    return follow_panel(
        request.user,
        actor_id,
        follow_url=reverse("follow_remote", args=[actor_host, username]),
        unfollow_url=reverse("unfollow_remote", args=[actor_host, username]),
        state_url=reverse("follow_state_remote", args=[actor_host, username]),
        handle=f"@{username}@{actor_host}",
    )


def _actor_profile_url(actor_data):
    """Return the actor's human-readable page, which AS2 §4.1 allows to be a Link."""
    url = actor_data.get("url")
    if isinstance(url, list):
        url = next((u for u in url if isinstance(u, str)), None) or (
            url[0] if url else None
        )
    if isinstance(url, dict):
        url = url.get("href")
    return url if isinstance(url, str) else ""


def _resolve_remote_actor(actor_host, username):
    """Return the actor IRI, skipping WebFinger when the actor is already known.

    The profile page caches the actor before the button is ever shown, so the
    common path costs no network round trip at all.
    """
    known = FediRemoteActor.objects.filter(host=actor_host, username=username).first()
    if known:
        return known.id
    actor_id, _data, _display, _avatar = discover_actor(username, actor_host)
    return actor_id


def _safe_next(request):
    """Return the caller's ``next`` when it points back into this site."""
    candidate = request.POST.get("next", "")
    if candidate and url_has_allowed_host_and_scheme(
        candidate,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return iri_to_uri(candidate)
    return ""


def _follow_response(request, panel, redirect_to, *, message=None):
    """Swap the button in place for HTMX, otherwise redirect with a toast."""
    if request.headers.get("HX-Request"):
        return render(
            request, "fedi/components/follow_button.html", {"follow": panel}
        )
    if message:
        messages.success(request, message)
    # A follow acted on from a list belongs back on that list, not on the
    # profile of whoever was followed.
    return redirect(_safe_next(request) or redirect_to)


@login_required
@require_POST
def follow_user(request, username):
    """Follow a local user.

    Sends a ``Follow`` activity per ActivityPub §7.1 *Following* when the
    target user is remote or records the relationship immediately for local
    accounts.
    """

    User = get_user_model()
    target = get_object_or_404(User, username=username)
    create_following(request.user.fediactor, target.fediactor.actor_id)
    panel = _local_follow_panel(request, target)
    return _follow_response(
        request,
        panel,
        reverse("actor", args=[username]),
        message=_("You now follow %(handle)s.") % {"handle": panel["handle"]},
    )


@login_required
@require_POST
def unfollow_user(request, username):
    """Unfollow a local user."""

    User = get_user_model()
    target = get_object_or_404(User, username=username)
    delete_following(request.user.fediactor, target.fediactor.actor_id)
    panel = _local_follow_panel(request, target)
    return _follow_response(
        request,
        panel,
        reverse("actor", args=[username]),
        message=_("You no longer follow %(handle)s.") % {"handle": panel["handle"]},
    )


@login_required
@require_POST
def follow_remote(request, actor_host, username):
    """Follow any remote ActivityPub actor.

    The request is recorded and the ``Follow`` handed to a worker, so the answer
    never waits on the remote server.
    """

    actor_id = _resolve_remote_actor(actor_host, username)
    create_following(request.user.fediactor, actor_id)
    panel = _remote_follow_panel(request, actor_host, username, actor_id=actor_id)
    return _follow_response(
        request,
        panel,
        reverse("remote_profile", args=[actor_host, username]),
        message=_("Follow request sent to %(handle)s.") % {"handle": panel["handle"]},
    )


@login_required
@require_POST
def unfollow_remote(request, actor_host, username):
    """Unfollow a remote actor, or withdraw a request that is still pending."""

    actor_id = _resolve_remote_actor(actor_host, username)
    was_pending = request.user.fediactor.following.filter(
        remote_actor_id=actor_id, state=FediFollowing.PENDING
    ).exists()
    delete_following(request.user.fediactor, actor_id)
    panel = _remote_follow_panel(request, actor_host, username, actor_id=actor_id)
    if was_pending:
        message = _("Follow request to %(handle)s withdrawn.")
    else:
        message = _("You no longer follow %(handle)s.")
    return _follow_response(
        request,
        panel,
        reverse("remote_profile", args=[actor_host, username]),
        message=message % {"handle": panel["handle"]},
    )


@login_required
def follow_state_user(request, username):
    """Return the follow button for a local account, for in-place refreshes."""
    User = get_user_model()
    target = get_object_or_404(User, username=username)
    panel = _local_follow_panel(request, target)
    return render(request, "fedi/components/follow_button.html", {"follow": panel})


@login_required
def follow_state_remote(request, actor_host, username):
    """Return the follow button for a remote account, for in-place refreshes."""
    remote_actor = FediRemoteActor.objects.filter(
        host=actor_host, username=username
    ).first()
    if remote_actor is None:
        raise Http404
    panel = _remote_follow_panel(
        request, actor_host, username, actor_id=remote_actor.id
    )
    return render(request, "fedi/components/follow_button.html", {"follow": panel})


def nodeinfo_wellknown(request):
    """Expose NodeInfo discovery document."""
    href_21 = request.build_absolute_uri(reverse("nodeinfo_2_1"))
    href_20 = request.build_absolute_uri(reverse("nodeinfo_2_0"))
    data = {
        "links": [
            {
                "rel": "http://nodeinfo.diaspora.software/ns/schema/2.1",
                "href": href_21,
            },
            {
                "rel": "http://nodeinfo.diaspora.software/ns/schema/2.0",
                "href": href_20,
            },
        ]
    }
    return JsonResponse(data)


def nodeinfo_2_1(request):
    """Expose basic NodeInfo 2.1 metadata."""
    if not settings.ACTIVITYPUB_ENABLED:
        raise Http404
    User = get_user_model()
    now = timezone.now()
    since_30 = now - timedelta(days=30)
    since_180 = now - timedelta(days=180)
    active_month = (
        FediActivity.objects.filter(
            created_at__gte=since_30, deleted_at__isnull=True
        )
        .values("actor__user_id")
        .distinct()
        .count()
    )
    active_halfyear = (
        FediActivity.objects.filter(
            created_at__gte=since_180, deleted_at__isnull=True
        )
        .values("actor__user_id")
        .distinct()
        .count()
    )
    local_posts = FediActivity.objects.filter(
        type="Create", payload__object__type="Note", deleted_at__isnull=True
    ).count()
    data = {
        "version": "2.1",
        "software": {
            "name": "MovieBuff",
            "version": settings.MOVIEBUFF_VERSION,
        },
        "protocols": ["activitypub"],
        "services": {"inbound": [], "outbound": []},
        "openRegistrations": True,
        "usage": {
            "users": {
                "total": User.objects.count(),
                "activeMonth": active_month,
                "activeHalfyear": active_halfyear,
            },
            "localPosts": local_posts,
        },
        "metadata": {},
    }
    return JsonResponse(data)


def nodeinfo_2_0(request):
    """Expose basic NodeInfo 2.0 metadata (compat)."""
    if not settings.ACTIVITYPUB_ENABLED:
        raise Http404
    User = get_user_model()
    now = timezone.now()
    since_30 = now - timedelta(days=30)
    since_180 = now - timedelta(days=180)
    active_month = (
        FediActivity.objects.filter(
            created_at__gte=since_30, deleted_at__isnull=True
        )
        .values("actor__user_id")
        .distinct()
        .count()
    )
    active_halfyear = (
        FediActivity.objects.filter(
            created_at__gte=since_180, deleted_at__isnull=True
        )
        .values("actor__user_id")
        .distinct()
        .count()
    )
    local_posts = FediActivity.objects.filter(
        type="Create", payload__object__type="Note", deleted_at__isnull=True
    ).count()
    data = {
        "version": "2.0",
        "software": {
            "name": "MovieBuff",
            "version": settings.MOVIEBUFF_VERSION,
        },
        "protocols": ["activitypub"],
        "services": {"inbound": [], "outbound": []},
        "openRegistrations": True,
        "usage": {
            "users": {
                "total": User.objects.count(),
                "activeMonth": active_month,
                "activeHalfyear": active_halfyear,
            },
            "localPosts": local_posts,
        },
        "metadata": {},
    }
    return JsonResponse(data)


def moviebuff_wellknown(request):
    """Optional simple well-known for MovieBuff software identification."""
    data = {"software": "moviebuff"}
    return JsonResponse(data)


def webfinger(request):
    """Return a minimal WebFinger JRD for a local ActivityPub actor."""
    if not settings.ACTIVITYPUB_ENABLED:
        raise Http404

    resource = request.GET.get("resource")
    if not resource:
        raise Http404

    # Accept either a WebFinger acct: URI or an HTTPS profile/actor URL
    username = None
    domain = None
    subject = resource

    if resource.startswith("acct:"):
        match = re.match(r"^acct:([^@]+)@([^@]+)$", resource)
        if not match:
            raise Http404
        username, domain = match.groups()
        subject = f"acct:{username}@{domain}"
    else:
        parsed = urlparse(resource)
        # WebFinger supports 'https' URIs as query targets (RFC 7033 §4.5)
        if parsed.scheme != "https":
            raise Http404
        domain = parsed.hostname
        match = re.match(r"^/(?:users|user)/([^/]+)/?", parsed.path)
        if not match:
            raise Http404
        username = match.group(1)
        # Canonicalize subject to the actor URL (RFC 7033 §4.4.1)
        subject = absolute_url(reverse("actor", args=[username]))

    parsed_domain = urlparse(settings.ACTIVITYPUB_DOMAIN.rstrip("/"))
    host = parsed_domain.hostname
    if domain != host:
        raise Http404

    User = get_user_model()
    try:
        user = User.objects.get(username=username)
    except User.DoesNotExist:
        raise Http404

    profile = get_or_create_profile(user)
    if not profile.fedi_enabled or not profile.fedi_discoverable:
        raise Http404

    actor_url = absolute_url(reverse("actor", args=[username]))
    profile_url = absolute_url(reverse("user_profile_legacy", args=[username]))
    aliases = [profile_url]
    if resource.startswith("acct:"):
        aliases.append(actor_url)
    else:
        aliases.append(f"acct:{username}@{host}")

    data = {
        "subject": subject,
        "aliases": aliases,
        "links": [
            {
                "rel": "self",
                "type": "application/activity+json",
                "href": actor_url,
            },
            {
                "rel": "http://webfinger.net/rel/profile-page",
                "type": "text/html",
                "href": profile_url,
            },
        ],
    }
    if profile.avatar_url:
        # WebFinger RFC 7033 §4.4 allows additional link relations such as avatars.
        media_type, _ = mimetypes.guess_type(profile.avatar_url)
        data["links"].append(
            {
                "rel": "http://webfinger.net/rel/avatar",
                "type": media_type or "image/jpeg",
                "href": profile.avatar_url,
            }
        )
    log_evt(
        "webfinger.get",
        resource=resource,
        href=actor_url,
        content_type="application/jrd+json",
        status=200,
    )
    return JsonResponse(data, content_type="application/jrd+json")


def actor(request, username):
    """Return an ActivityPub Person or HTML profile for a local user."""
    User = get_user_model()
    user = get_object_or_404(User, username=username)
    profile = get_or_create_profile(user)

    if not _wants_activitypub(request):
        from users.views import user_profile as html_user_profile
        return html_user_profile(request, username)

    if not settings.ACTIVITYPUB_ENABLED or not profile.fedi_enabled:
        raise Http404

    actor = user.fediactor

    actor_url = absolute_url(reverse("actor", args=[username]))
    inbox_url = absolute_url(reverse("inbox", args=[username]))
    outbox_url = absolute_url(reverse("outbox", args=[username]))
    followers_url = absolute_url(reverse("followers", args=[username]))
    following_url = absolute_url(reverse("following", args=[username]))
    shared_inbox_url = absolute_url(reverse("shared_inbox"))

    # Extend AS2 context to include a MovieBuff namespace and software hint.
    # ActivityStreams 2.0 allows extension terms via JSON-LD contexts.
    mb_ns = (settings.ACTIVITYPUB_DOMAIN.rstrip("/") or "https://example.com") + "/ns#"
    data = {
        "@context": [
            "https://www.w3.org/ns/activitystreams",
            {"mb": mb_ns},
        ],
        "id": actor_url,
        "type": "Person",
        "preferredUsername": user.username,
        "name": user.username,
        "summary": "",
        "url": actor_url,
        "inbox": inbox_url,
        "outbox": outbox_url,
        "followers": followers_url,
        "following": following_url,
        "discoverable": actor.discoverable,
        "manuallyApprovesFollowers": False,
        "endpoints": {"sharedInbox": shared_inbox_url},
        "publicKey": {
            "id": f"{actor_url}#main-key",
            "owner": actor_url,
            "publicKeyPem": actor.public_key_pem,
        },
        # Non-standard extension to advertise the software name as a fallback.
        "mb:software": "moviebuff",
    }
    if profile.avatar_url:
        # ActivityStreams 2.0 Vocabulary §2.3 allows Actors to expose an ``icon``
        # image representing the user.
        data["icon"] = {"type": "Image", "url": profile.avatar_url}

    response = JsonResponse(data, content_type="application/activity+json")
    response["Vary"] = "Accept"
    log_evt(
        "actor.get",
        accept_header=request.META.get("HTTP_ACCEPT", ""),
        content_type="application/activity+json",
        vary_accept=True,
        actor_id=actor_url,
        inbox=inbox_url,
        outbox=outbox_url,
        followers=followers_url,
        following=following_url,
        public_key_id=f"{actor_url}#main-key",
        status=200,
        match_actor_href=True,
    )
    return response


def outbox(request, username):
    """Return a paginated outbox for a local user."""
    if not settings.ACTIVITYPUB_ENABLED:
        raise Http404

    User = get_user_model()
    user = get_object_or_404(User, username=username)
    profile = get_or_create_profile(user)
    if not _wants_activitypub(request):
        return render_timeline(request, user)

    if not profile.fedi_enabled:
        raise Http404

    actor = user.fediactor
    include_followers = False
    if "Signature" in request.headers:
        try:
            signed_actor, _ = verify_http_signature(request)
            include_followers = actor.followers.filter(
                remote_actor_id=signed_actor.get("id"),
                state=FediFollower.ACCEPTED,
            ).exists()
        except HttpSignatureError:
            include_followers = False

    visibility_filter = ["public"]
    if include_followers:
        visibility_filter.append("followers")
    activities = (
        actor.activities.filter(
            deleted_at__isnull=True, visibility__in=visibility_filter
        ).order_by("-created_at")
    )
    outbox_url = absolute_url(reverse("outbox", args=[username]))
    total = activities.count()
    page = request.GET.get("page")

    if page:
        try:
            page = int(page)
        except ValueError:
            raise Http404
        last_page = max(1, ceil(total / PAGE_SIZE)) if total else 1
        start = (page - 1) * PAGE_SIZE
        end = start + PAGE_SIZE
        items = [a.payload for a in activities[start:end]]
        data = {
            "@context": ["https://www.w3.org/ns/activitystreams"],
            "id": f"{outbox_url}?page={page}",
            "type": "OrderedCollectionPage",
            "partOf": outbox_url,
            "orderedItems": items,
        }
        if page < last_page:
            data["next"] = f"{outbox_url}?page={page + 1}"
        if page > 1:
            data["prev"] = f"{outbox_url}?page={page - 1}"
        response = JsonResponse(data, content_type="application/activity+json")
        response["Vary"] = "Accept"
        return response

    last_page = max(1, ceil(total / PAGE_SIZE)) if total else 1
    data = {
        "@context": ["https://www.w3.org/ns/activitystreams"],
        "id": outbox_url,
        "type": "OrderedCollection",
        "totalItems": total,
        "first": f"{outbox_url}?page=1",
        "last": f"{outbox_url}?page={last_page}",
    }
    response = JsonResponse(data, content_type="application/activity+json")
    response["Vary"] = "Accept"
    return response


def _wants_collection_json(request) -> bool:
    """Return True when a peer asks a follow collection for its wire form."""
    accept = request.META.get("HTTP_ACCEPT", "")
    return "application/activity+json" in accept or "application/ld+json" in accept


def _row_follow_panel(request, row, *, next_url, relation):
    """Return the button for one row of a follow list."""
    if row["is_local"]:
        args = [row["username"]]
        names = ("follow_user", "unfollow_user", "follow_state_user")
    else:
        args = [row["host"], row["username"]]
        names = ("follow_remote", "unfollow_remote", "follow_state_remote")
    follow_url, unfollow_url, state_url = (reverse(n, args=args) for n in names)
    return follow_panel(
        request.user,
        row["actor_id"],
        follow_url=follow_url,
        unfollow_url=unfollow_url,
        state_url=state_url,
        handle=row["handle"],
        next_url=next_url,
        # One poll per pending row would turn a page into a burst of requests.
        live=False,
        relation=relation,
    )


def _follow_collection_page(request, username, *, kind):
    """Render the readable side of a followers or following collection."""
    User = get_user_model()
    user = get_object_or_404(User, username=username)
    profile = get_or_create_profile(user)
    is_owner = request.user.is_authenticated and request.user == user
    # A member who left the Fediverse keeps their own lists, and shows nobody else.
    if not profile.fedi_enabled and not is_owner:
        raise Http404

    actor = getattr(user, "fediactor", None)
    rows = follow_rows(actor, kind, include_pending=is_owner)
    page_obj = Paginator(rows, FOLLOW_LIST_PAGE_SIZE).get_page(request.GET.get("page"))
    here = request.get_full_path()
    relations = relations_of(request.user, [r["actor_id"] for r in page_obj.object_list])
    for row in page_obj.object_list:
        row["is_self"] = (
            row["is_local"]
            and request.user.is_authenticated
            and row["username"] == request.user.username
        )
        row["follow"] = (
            None
            if row["is_self"] or not row["actionable"]
            else _row_follow_panel(
                request,
                row,
                next_url=here,
                relation=relations.get(row["actor_id"]),
            )
        )
    return render(
        request,
        "fedi/follow_list.html",
        {
            "profile_user": user,
            "active_tab": kind,
            "rows": page_obj.object_list,
            "page_obj": page_obj,
            "is_owner": is_owner,
            "counts": follow_counts(actor, include_pending=is_owner),
        },
    )


def followers(request, username):
    """Return a paginated followers collection for a local user."""
    if not settings.ACTIVITYPUB_ENABLED:
        raise Http404

    if not _wants_collection_json(request):
        return _follow_collection_page(request, username, kind=FOLLOWERS)

    User = get_user_model()
    try:
        user = User.objects.get(username=username)
    except User.DoesNotExist:
        raise Http404

    profile = get_or_create_profile(user)
    if not profile.fedi_enabled:
        raise Http404

    actor = user.fediactor
    followers_url = absolute_url(reverse("followers", args=[username]))
    followers_qs = actor.followers.filter(state=FediFollower.ACCEPTED).order_by("-created_at")
    total = followers_qs.count()
    page = request.GET.get("page")

    if page:
        try:
            page = int(page)
        except ValueError:
            raise Http404
        last_page = max(1, ceil(total / PAGE_SIZE)) if total else 1
        start = (page - 1) * PAGE_SIZE
        end = start + PAGE_SIZE
        items = [f.remote_actor_id for f in followers_qs[start:end]]
        data = {
            "@context": ["https://www.w3.org/ns/activitystreams"],
            "id": f"{followers_url}?page={page}",
            "type": "OrderedCollectionPage",
            "partOf": followers_url,
            "orderedItems": items,
        }
        if page < last_page:
            data["next"] = f"{followers_url}?page={page + 1}"
        if page > 1:
            data["prev"] = f"{followers_url}?page={page - 1}"
        response = JsonResponse(data, content_type="application/activity+json")
        response["Vary"] = "Accept"
        return response

    last_page = max(1, ceil(total / PAGE_SIZE)) if total else 1
    data = {
        "@context": ["https://www.w3.org/ns/activitystreams"],
        "id": followers_url,
        "type": "OrderedCollection",
        "totalItems": total,
        "first": f"{followers_url}?page=1",
        "last": f"{followers_url}?page={last_page}",
    }
    response = JsonResponse(data, content_type="application/activity+json")
    response["Vary"] = "Accept"
    return response


def following(request, username):
    """Return a paginated following collection for a local user."""
    if not settings.ACTIVITYPUB_ENABLED:
        raise Http404

    if not _wants_collection_json(request):
        return _follow_collection_page(request, username, kind=FOLLOWING)

    User = get_user_model()
    try:
        user = User.objects.get(username=username)
    except User.DoesNotExist:
        raise Http404

    profile = get_or_create_profile(user)
    if not profile.fedi_enabled:
        raise Http404

    actor = user.fediactor
    following_url = absolute_url(reverse("following", args=[username]))
    following_qs = actor.following.filter(state=FediFollowing.ACCEPTED).order_by("-created_at")
    total = following_qs.count()
    page = request.GET.get("page")

    if page:
        try:
            page = int(page)
        except ValueError:
            raise Http404
        last_page = max(1, ceil(total / PAGE_SIZE)) if total else 1
        start = (page - 1) * PAGE_SIZE
        end = start + PAGE_SIZE
        items = [f.remote_actor_id for f in following_qs[start:end]]
        data = {
            "@context": ["https://www.w3.org/ns/activitystreams"],
            "id": f"{following_url}?page={page}",
            "type": "OrderedCollectionPage",
            "partOf": following_url,
            "orderedItems": items,
        }
        if page < last_page:
            data["next"] = f"{following_url}?page={page + 1}"
        if page > 1:
            data["prev"] = f"{following_url}?page={page - 1}"
        response = JsonResponse(data, content_type="application/activity+json")
        response["Vary"] = "Accept"
        return response

    last_page = max(1, ceil(total / PAGE_SIZE)) if total else 1
    data = {
        "@context": ["https://www.w3.org/ns/activitystreams"],
        "id": following_url,
        "type": "OrderedCollection",
        "totalItems": total,
        "first": f"{following_url}?page=1",
        "last": f"{following_url}?page={last_page}",
    }
    response = JsonResponse(data, content_type="application/activity+json")
    response["Vary"] = "Accept"
    return response


def activity(request, activity_id):
    """Return a single Activity by its AP ID."""
    if not settings.ACTIVITYPUB_ENABLED:
        raise Http404

    accept = request.META.get("HTTP_ACCEPT", "")
    if "application/activity+json" not in accept and "application/ld+json" not in accept:
        raise Http404

    ap_id = absolute_url(reverse("activity", args=[str(activity_id)]))
    try:
        activity = FediActivity.objects.get(ap_id=ap_id)
    except FediActivity.DoesNotExist:
        raise Http404

    if activity.deleted_at:
        return HttpResponse(status=410)

    response = JsonResponse(activity.payload, content_type="application/activity+json")
    response["Vary"] = "Accept"
    return response


def note_object(request, note_uuid):
    """Render a Note by its canonical object ID."""
    if not settings.ACTIVITYPUB_ENABLED:
        raise Http404

    note_id = absolute_url(reverse("note_object", args=[note_uuid]))
    act = (
        FediActivity.objects
        .filter(deleted_at__isnull=True, payload__object__id=note_id)
        .order_by("-created_at")
        .first()
    )
    if not act:
        return HttpResponse(status=404)

    obj = act.payload.get("object", {})
    if _wants_activitypub(request):
        response = JsonResponse(obj, content_type="application/activity+json")
        response["Vary"] = "Accept"
        return response

    url = obj.get("url")
    movie = _ensure_movie_from_note(obj)
    if not movie:
        mid = _movie_id_from_links(obj)
        movie = Movie.objects.filter(id=mid).first() if mid else None
    movie_page = _movie_page(movie)
    title = movie.title if movie else obj.get("content", "")
    year = movie.release_date.year if movie and movie.release_date else None
    attachment_url = _attachment_url(obj)
    poster = movie.poster_url_small if movie else attachment_url
    content = _sanitize_html(obj.get("content", ""))
    rating = obj.get("rating")
    review = obj.get("review")
    parts = [content] if content else []
    if rating is not None:
        parts.append(f"Rated {rating}/5")
    if review:
        parts.append(f"<p>{_sanitize_html(review)}</p>")
    content = mark_safe(
        localize_movie_links("<br>".join([p for p in parts if p]), movie_page)
    )
    tags = _build_tags(obj)
    created = act.created_at
    reply_count = (
        FediReply.objects.filter(parent_note_id=note_id, deleted_at__isnull=True)
        .count()
    )
    meta = format_html(
        '<time datetime="{}" title="{}">{} ago</time> • <a href="{}">Permalink</a> • <a href="{}">{} replies</a> • {}',
        created.isoformat(),
        created.strftime("%Y-%m-%d %H:%M"),
        timesince(created),
        note_id,
        note_id,
        reply_count,
        act.visibility.capitalize(),
    )
    headline_text = f"{title} ({year})" if year else title

    context = {
        "headline_text": headline_text,
        "headline_href": url,
        "thumb_url": poster,
        "body_html": content,
        "tags": tags,
        "meta": meta,
        "note_id": note_id,
        "owner": getattr(act.actor, "user", None),
        "movie_id": getattr(movie, "id", None),
    }

    # Replies pour cette note (tri chronologique)
    replies_qs = (
        FediReply.objects.filter(parent_note_id=note_id, deleted_at__isnull=True)
        .select_related("parent_reply")
        .order_by("published", "id")
    )
    replies = list(replies_qs)
    schedule_revalidation([(r.ap_id, FediRemoteState.REPLY) for r in replies])

    # Construire un arbre (roots = replies top-level ; chaque reply a .children)
    nodes_by_id = {}
    roots = []
    for r in replies:
        r.child_nodes = []
        nodes_by_id[r.id] = r
    for r in replies:
        if r.parent_reply_id:
            parent = nodes_by_id.get(r.parent_reply_id)
            if parent:
                parent.child_nodes.append(r)
            else:
                # Parent manquant (edge-case) → considérer comme racine
                roots.append(r)
        else:
            roots.append(r)

    context["reply_tree"] = roots
    response = render(request, "fedi/note.html", context)
    response["Vary"] = "Accept"
    return response


def note_likes(request, note_uuid):
    """Return the ``likes`` Collection for a local Note.

    See ActivityPub §5.7 "Likes Collection".
    """
    if not settings.ACTIVITYPUB_ENABLED:
        raise Http404

    accept = request.META.get("HTTP_ACCEPT", "")
    if "application/activity+json" not in accept and "application/ld+json" not in accept:
        raise Http404

    note_id = absolute_url(reverse("note_object", args=[note_uuid]))
    if not _find_activity_by_note_id(note_id):
        raise Http404

    likes_url = absolute_url(reverse("note_likes", args=[note_uuid]))
    likes_qs = FediLike.objects.filter(parent_note_id=note_id).order_by("created_at")
    data = {
        "@context": ["https://www.w3.org/ns/activitystreams"],
        "id": likes_url,
        "type": "Collection",
        "totalItems": likes_qs.count(),
        "items": [l.raw for l in likes_qs],
    }
    response = JsonResponse(data, content_type="application/activity+json")
    response["Vary"] = "Accept"
    return response


def note_shares(request, note_uuid):
    """Return the ``shares`` Collection for a local Note.

    See ActivityPub §5.8 "Shares Collection".
    """
    if not settings.ACTIVITYPUB_ENABLED:
        raise Http404

    accept = request.META.get("HTTP_ACCEPT", "")
    if "application/activity+json" not in accept and "application/ld+json" not in accept:
        raise Http404

    note_id = absolute_url(reverse("note_object", args=[note_uuid]))
    if not _find_activity_by_note_id(note_id):
        raise Http404

    shares_url = absolute_url(reverse("note_shares", args=[note_uuid]))
    shares_qs = FediShare.objects.filter(parent_note_id=note_id).order_by(
        "created_at"
    )
    data = {
        "@context": ["https://www.w3.org/ns/activitystreams"],
        "id": shares_url,
        "type": "Collection",
        "totalItems": shares_qs.count(),
        "items": [s.raw for s in shares_qs],
    }
    response = JsonResponse(data, content_type="application/activity+json")
    response["Vary"] = "Accept"
    return response


def note(request, activity_id):
    """Redirect to the canonical ``/notes/<uuid>`` permalink for this Note."""
    if not settings.ACTIVITYPUB_ENABLED:
        raise Http404

    activity_url = absolute_url(reverse("activity", args=[str(activity_id)]))
    try:
        activity = FediActivity.objects.get(ap_id=activity_url)
    except FediActivity.DoesNotExist:
        raise Http404

    if activity.deleted_at:
        return HttpResponse(status=410)

    obj = activity.payload.get("object", {})
    note_id = obj.get("id")
    if note_id:
        return redirect(note_id)
    raise Http404


@csrf_exempt
def shared_inbox(request):
    """Basic shared inbox routing.

    Quickly parses recipients and enqueues processing for each local user.
    """
    if not settings.ACTIVITYPUB_ENABLED:
        raise Http404
    if request.method != "POST":
        return HttpResponse(status=405)
    if not _is_activitypub_content_type(request):
        return HttpResponse(status=415)
    if len(request.body) > settings.FEDI_INBOX_MAX_BODY:
        return HttpResponse(status=413)

    try:
        activity = json.loads(request.body)
    except Exception:
        return HttpResponse(status=400)

    recipients = []
    for field in ("to", "cc"):
        val = activity.get(field, [])
        if isinstance(val, str):
            recipients.append(val)
        elif isinstance(val, list):
            recipients.extend(val)

    domain = urlparse(settings.ACTIVITYPUB_DOMAIN).netloc.lower()
    usernames = set()
    for url in recipients:
        parsed = urlparse(url)
        if parsed.netloc.lower() != domain:
            continue
        match = re.match(r"^/users/([^/]+)$", parsed.path.rstrip("/"))
        if match:
            usernames.add(match.group(1))

    for username in usernames:
        try:
            inbox(request, username)
        except Http404:
            continue

    return HttpResponse(status=202)


@csrf_exempt
def inbox(request, username):
    """Queue processing of an inbound ActivityPub activity."""
    if not settings.ACTIVITYPUB_ENABLED:
        raise Http404
    if request.method != "POST":
        return HttpResponse(status=405)
    if not _is_activitypub_content_type(request):
        return HttpResponse(status=415)
    if len(request.body) > settings.FEDI_INBOX_MAX_BODY:
        return HttpResponse(status=413)
    ip = request.META.get("REMOTE_ADDR", "")
    if ip:
        key = f"fedi:inbox:{ip}"
        count = cache.get(key, 0)
        if count >= settings.FEDI_INBOX_RATELIMIT:
            return HttpResponse(status=429)
        cache.set(key, count + 1, 60)
    if "Signature" not in request.headers:
        return HttpResponse(status=401)
    User = get_user_model()
    try:
        user = User.objects.get(username=username)
    except User.DoesNotExist:
        raise Http404
    get_or_create_profile(user)
    actor = getattr(user, "fediactor", None)
    if not actor:
        raise Http404
    canonicalize_local_actor(actor, save=True)
    try:
        json.loads(request.body)
    except Exception:
        return HttpResponse(status=400)
    rec = FediInboxActivity.objects.create(
        actor=actor,
        body=request.body.decode(),
        headers={k: v for k, v in request.headers.items()},
        method=request.method,
        path=request.get_full_path(),
    )
    process_inbox_activity.delay(rec.id)
    return HttpResponse(status=202)



def stream(request):
    """Server-Sent Events stream for live updates."""
    if not getattr(settings, "FEDI_PUSH_UPDATES_ENABLED", False):
        raise Http404()
    response = StreamingHttpResponse(event_stream(), content_type="text/event-stream")
    response["Cache-Control"] = "no-cache"
    return response
