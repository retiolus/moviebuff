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
from django.utils import timezone
from urllib.parse import urlparse
from math import ceil
from datetime import timedelta
import json
import re
import time
import uuid
import logging
import bleach
import mimetypes

from django.db.models import Count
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
    build_signed_headers,
    post_activity,
    ap_actor,
    same_host_path,
    normalize_ap_id,
    ensure_movie,
)
from .utils_remote import parse_remote_movie_activity
from .tasks import backfill_posts
from .utils_actor import canonicalize_local_actor
from fedi.swr import schedule_revalidation
from fedi.sse import event_stream
from fedi.actors.services import create_following, delete_following
import requests
from moviebuff.logs import log_evt

PAGE_SIZE = 10
TIMELINE_PAGE_SIZE = 20

ALLOWED_TAGS = ["a", "b", "i", "em", "strong", "p", "br", "span"]
ALLOWED_ATTRS = {
    "a": ["href", "rel", "class"],
    "span": ["class", "translate"],
}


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


_movie_re = re.compile(r"/movies/details/(?P<id>\d+)")


def _extract_movie_id(url: str | None) -> int | None:
    if not url:
        return None
    match = _movie_re.search(url)
    if match:
        try:
            return int(match.group("id"))
        except ValueError:
            return None
    return None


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
    return bleach.clean(html or "", tags=ALLOWED_TAGS, attributes=ALLOWED_ATTRS)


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
    movie = ensure_movie(
        tmdb_id=tmdb_id,
        imdb_id=imdb_id,
        title="",
        overview="",
        release_date=timezone.now().date(),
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
            mid = (
                _extract_movie_id(obj.get("content"))
                or _extract_movie_id(obj.get("url"))
            )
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
        content = "<br>".join([p for p in parts if p])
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
                "headline_href": url,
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
            mid = _extract_movie_id(obj.get("content")) or _extract_movie_id(
                obj.get("url")
            )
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
        content = "<br>".join([p for p in parts if p])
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
                "headline_href": url,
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
            mid = _extract_movie_id(obj.get("content")) or _extract_movie_id(
                obj.get("url")
            )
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
        content = "<br>".join([p for p in parts if p])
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
                "headline_href": url,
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

    resource = f"acct:{username}@{actor_host}"
    try:
        wf_resp = requests.get(
            f"https://{actor_host}/.well-known/webfinger",
            params={"resource": resource},
            headers={"Accept": "application/jrd+json"},
            timeout=10,
        )
    except requests.RequestException:
        raise Http404
    if wf_resp.status_code != 200:
        raise Http404
    wf_data = wf_resp.json()
    actor_id = None
    for link in wf_data.get("links", []):
        if (
            link.get("rel") == "self"
            and link.get("type") in ("application/activity+json", "application/ld+json")
        ):
            actor_id = link.get("href")
            break
    if not actor_id:
        raise Http404

    actor_data = fetch_actor(actor_id)
    supports_follow = is_moviebuff_actor(actor_id, actor_data)
    icon = actor_data.get("icon")
    avatar_url = icon.get("url", "") if isinstance(icon, dict) else ""
    display_name = actor_data.get("name") or actor_data.get("preferredUsername", "")
    host = urlparse(actor_id).hostname or actor_host
    remote_actor, _ = FediRemoteActor.objects.update_or_create(
        id=actor_id,
        defaults={
            "username": username,
            "display_name": display_name or username,
            "avatar_url": avatar_url,
            "host": host,
        },
    )
    schedule_revalidation([(actor_id, FediRemoteState.ACTOR)])

    tab = request.GET.get("tab", "activity")
    desired_tag = None
    if tab == "watched":
        desired_tag = "Watched"
    elif tab == "watchlist":
        desired_tag = "Watchlist"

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
    for act in qs:
        obj = act["payload"].get("object", {})
        obj_id = obj.get("id")
        if not obj_id or obj_id in seen:
            continue
        seen.add(obj_id)
        parsed = parse_remote_movie_activity(act["payload"])
        tags = _tags_from_parsed(parsed) if parsed else _build_tags(obj)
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
            mid = _extract_movie_id(obj.get("content")) or _extract_movie_id(
                obj.get("url")
            )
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
        content = "<br>".join([p for p in parts if p])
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
                "headline_href": url,
                "thumb_url": poster,
                "body_html": mark_safe(content),
                "tags": act["tags"],
                "meta": meta,
                "note_id": note_id,
            }
        )

    is_following = False
    follow_state = None
    if request.user.is_authenticated:
        actor = getattr(request.user, "fediactor", None)
        if actor:
            following = actor.following.filter(remote_actor_id=remote_actor.id).first()
            if following:
                follow_state = following.state
                is_following = following.state == FediFollowing.ACCEPTED

    context = {
        "remote_actor": remote_actor,
        "activities": activities,
        "page_obj": page_obj,
        "active_tab": tab,
        "supports_follow": supports_follow,
        "is_following": is_following,
        "follow_state": follow_state,
    }
    return render(request, "fedi/remote_profile.html", context)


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
    return redirect("actor", username=username)


@login_required
@require_POST
def unfollow_user(request, username):
    """Unfollow a local user."""

    User = get_user_model()
    target = get_object_or_404(User, username=username)
    delete_following(request.user.fediactor, target.fediactor.actor_id)
    return redirect("actor", username=username)


@login_required
@require_POST
def follow_remote(request, actor_host, username):
    """Follow a remote actor discovered via WebFinger.

    Returns ``400`` if the remote actor does not advertise MovieBuff support.
    """

    resource = f"acct:{username}@{actor_host}"
    try:
        wf_resp = requests.get(
            f"https://{actor_host}/.well-known/webfinger",
            params={"resource": resource},
            headers={"Accept": "application/jrd+json"},
            timeout=10,
        )
    except requests.RequestException:
        raise Http404
    if wf_resp.status_code != 200:
        raise Http404
    wf_data = wf_resp.json()
    actor_id = None
    for link in wf_data.get("links", []):
        if (
            link.get("rel") == "self"
            and link.get("type") in ("application/activity+json", "application/ld+json")
        ):
            actor_id = link.get("href")
            break
    if not actor_id:
        raise Http404

    actor_data = fetch_actor(actor_id)
    if not is_moviebuff_actor(actor_id, actor_data):
        return HttpResponse(status=400)
    create_following(request.user.fediactor, actor_id)
    return redirect("remote_profile", actor_host=actor_host, username=username)


@login_required
@require_POST
def unfollow_remote(request, actor_host, username):
    """Unfollow a remote actor discovered via WebFinger."""

    remote_actor = FediRemoteActor.objects.filter(
        host=actor_host, username=username
    ).first()
    actor_id = remote_actor.id if remote_actor else None
    if not actor_id:
        resource = f"acct:{username}@{actor_host}"
        try:
            wf_resp = requests.get(
                f"https://{actor_host}/.well-known/webfinger",
                params={"resource": resource},
                headers={"Accept": "application/jrd+json"},
                timeout=10,
            )
        except requests.RequestException:
            raise Http404
        if wf_resp.status_code != 200:
            raise Http404
        wf_data = wf_resp.json()
        for link in wf_data.get("links", []):
            if (
                link.get("rel") == "self"
                and link.get("type") in ("application/activity+json", "application/ld+json")
            ):
                actor_id = link.get("href")
                break
        if not actor_id:
            raise Http404
    delete_following(request.user.fediactor, actor_id)
    return redirect("remote_profile", actor_host=actor_host, username=username)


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


def followers(request, username):
    """Return a paginated followers collection for a local user."""
    if not settings.ACTIVITYPUB_ENABLED:
        raise Http404

    accept = request.META.get("HTTP_ACCEPT", "")
    if "application/activity+json" not in accept and "application/ld+json" not in accept:
        raise Http404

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

    accept = request.META.get("HTTP_ACCEPT", "")
    if "application/activity+json" not in accept and "application/ld+json" not in accept:
        raise Http404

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
        mid = _extract_movie_id(obj.get("content")) or _extract_movie_id(url)
        movie = Movie.objects.filter(id=mid).first() if mid else None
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
    content = mark_safe("<br>".join([p for p in parts if p]))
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
    """Handle activities delivered to the shared inbox."""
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

    if not usernames and activity.get("type") == "Delete":
        target_id = _extract_delete_target_id(activity.get("object"))
        if target_id:
            reply = (
                FediReply.objects.select_related("parent__actor__user")
                .filter(ap_id=target_id)
                .first()
            )
            if (
                reply
                and reply.parent
                and reply.parent.actor
                and reply.parent.actor.user
            ):
                try:
                    inbox(request, reply.parent.actor.user.username)
                except Http404:
                    pass

    return HttpResponse(status=202)


@csrf_exempt
def inbox(request, username):
    """Handle incoming activities for a local user."""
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

    User = get_user_model()
    try:
        user = User.objects.get(username=username)
    except User.DoesNotExist:
        raise Http404

    profile = get_or_create_profile(user)
    actor = getattr(user, "fediactor", None)
    if not actor:
        raise Http404

    canonicalize_local_actor(actor, save=True)
    actor_url = actor.actor_id

    try:
        activity = json.loads(request.body)
    except Exception as exc:
        log_evt(
            "inbox.post.invalid_json",
            error_class=exc.__class__.__name__,
            error_msg=str(exc),
            body=request.body,
        )
        return HttpResponse(status=400)

    ap_type = activity.get("type", "unknown")
    log_evt(
        "inbox.post.received",
        ap_type=ap_type,
        activity_id=activity.get("id"),
        remote_actor=activity.get("actor", ""),
        object_id=activity.get("object"),
        content_type=request.content_type,
        http_method=request.method,
        ip=ip,
        user_agent=request.META.get("HTTP_USER_AGENT", ""),
        has_signature="Signature" in request.headers,
        has_digest="Digest" in request.headers,
    )

    log_evt(
        "inbox.signature.verify.start",
        ap_type=ap_type,
        activity_id=activity.get("id"),
        remote_actor=activity.get("actor", ""),
        object_id=activity.get("object"),
        has_signature="Signature" in request.headers,
        has_digest="Digest" in request.headers,
    )
    if "Signature" not in request.headers:
        log_evt(
            "inbox.signature.missing",
            ap_type=ap_type,
            activity_id=activity.get("id"),
            remote_actor=activity.get("actor", ""),
            status=401,
        )
        return HttpResponse(status=401)
    try:
        signed_actor, key_id = verify_http_signature(request)
    except HttpSignatureError as exc:
        log_evt(
            "inbox.signature.verified",
            ok=False,
            error_class=exc.__class__.__name__,
            error_msg=str(exc),
            status=401,
        )
        return HttpResponse(status=401)

    log_evt(
        "inbox.signature.verified",
        ok=True,
        key_id=key_id,
        owner=signed_actor.get("id"),
        status=202,
    )

    remote_actor_id = activity.get("actor")
    if isinstance(remote_actor_id, dict):
        remote_actor_id = remote_actor_id.get("id")
    key_owner = key_id.split("#", 1)[0]
    signed_actor_id = signed_actor.get("id")
    if not remote_actor_id or normalize_ap_id(remote_actor_id) != normalize_ap_id(key_owner):
        log_evt(
            "inbox.signature.actor_mismatch",
            ap_type=ap_type,
            activity_id=activity.get("id"),
            remote_actor=remote_actor_id,
            owner=signed_actor_id,
            key_id=key_id,
            status=401,
        )
        return HttpResponse(status=401)
    obj = activity.get("object")
    obj_id = obj.get("id") if isinstance(obj, dict) else obj

    log_evt(
        "inbox.route.type",
        ap_type=ap_type,
        activity_id=activity.get("id"),
        remote_actor=remote_actor_id,
        object_id=obj_id,
    )

    activity_type = ap_type
    if activity_type == "Like":
        # ActivityStreams 2.0 Vocabulary "Like" (docs/activitypub/as2-vocab.html)
        if not obj_id:
            return HttpResponse(status=202)
        obj_id = normalize_ap_id(obj_id)
        if not _find_activity_by_note_id(obj_id):
            return HttpResponse(status=202)
        ap_id = activity.get("id")
        if not ap_id:
            return HttpResponse(status=202)
        FediLike.objects.update_or_create(
            ap_id=normalize_ap_id(ap_id),
            defaults={
                "parent_note_id": obj_id,
                "actor_id": remote_actor_id,
                "raw": activity,
            },
        )
        log_evt(
            "note.like.received",
            ap_type="Like",
            activity_id=activity.get("id"),
            remote_actor=remote_actor_id,
            object_id=obj_id,
        )
        return HttpResponse(status=202)

    if activity_type == "Announce":
        # ActivityStreams 2.0 Vocabulary "Announce" (docs/activitypub/as2-vocab.html)
        if not obj_id:
            return HttpResponse(status=202)
        obj_id = normalize_ap_id(obj_id)
        if not _find_activity_by_note_id(obj_id):
            return HttpResponse(status=202)
        ap_id = activity.get("id")
        if not ap_id:
            return HttpResponse(status=202)
        FediShare.objects.update_or_create(
            ap_id=normalize_ap_id(ap_id),
            defaults={
                "parent_note_id": obj_id,
                "actor_id": remote_actor_id,
                "raw": activity,
            },
        )
        log_evt(
            "note.share.received",
            ap_type="Announce",
            activity_id=activity.get("id"),
            remote_actor=remote_actor_id,
            object_id=obj_id,
        )
        return HttpResponse(status=202)
    if activity_type == "Create":
        obj = activity.get("object", {})
        if isinstance(obj, dict) and obj.get("type") == "Note":
            _ensure_movie_from_note(obj)
            if (
                not obj.get("inReplyTo")
                and FediFollowing.objects.filter(
                    actor=actor,
                    remote_actor_id=remote_actor_id,
                    state=FediFollowing.ACCEPTED,
                ).exists()
            ):
                icon = signed_actor.get("icon")
                avatar_url = icon.get("url", "") if isinstance(icon, dict) else ""
                username = signed_actor.get("preferredUsername", "")
                display_name = signed_actor.get("name", "") or username
                host = urlparse(remote_actor_id).netloc
                remote_actor_obj, _ = FediRemoteActor.objects.update_or_create(
                    id=remote_actor_id,
                    defaults={
                        "username": username,
                        "display_name": display_name,
                        "avatar_url": avatar_url,
                        "host": host,
                    },
                )
                ap_id = activity.get("id")
                if ap_id:
                    FediRemoteActivity.objects.update_or_create(
                        ap_id=normalize_ap_id(ap_id),
                        defaults={
                            "remote_actor": remote_actor_obj,
                            "type": activity_type,
                            "payload": activity,
                        },
                    )
            in_reply_to = obj.get("inReplyTo")
            parent = None
            parent_note_id = None
            parent_reply = None
            parent_reply_ap_id = ""
            depth = 1
            if in_reply_to:
                in_reply_to = normalize_ap_id(in_reply_to)
                # 1) Cas top-level : on répond directement à la note locale
                parent = _find_activity_by_note_id(in_reply_to)
                if parent:
                    parent_note_id = in_reply_to
                else:
                    # 2) Cas nested : on répond à une reply déjà connue
                    try:
                        parent_reply = FediReply.objects.get(ap_id=in_reply_to)
                        parent = parent_reply.parent  # FediActivity local (Create de la note)
                        parent_note_id = parent_reply.parent_note_id
                        parent_reply_ap_id = in_reply_to
                        depth = (parent_reply.depth or 1) + 1
                    except FediReply.DoesNotExist:
                        parent_reply = None
            # Fallback (optionnel) : si certaines implémentations mettent un 'conversation'
            # qui pointe la note locale (peu fréquent côté Mastodon/others), on l’accepte.
            if not parent and obj.get("conversation"):
                conv = normalize_ap_id(obj.get("conversation"))
                p2 = _find_activity_by_note_id(conv)
                if p2:
                    parent = p2
                    parent_note_id = conv
                    depth = 1  # top-level du point de vue de la note locale
            # Si on n'a ni parent local ni parent reply connu → on ignore (202).
            if not parent:
                return HttpResponse(status=202)
            # --- enrichissement auteur (inchangé) ---
            actor_data = {"id": remote_actor_id}
            if remote_actor_id:
                try:
                    actor_data = fetch_actor(remote_actor_id)
                except HttpSignatureError:
                    actor_data = {"id": remote_actor_id}
            author_fields = _actor_brief(actor_data)
            # --- normalisation date & contenu (inchangé) ---
            published = parse_datetime(obj.get("published") or "")
            if published is None:
                published = timezone.now()
            elif published.tzinfo is None:
                published = published.replace(tzinfo=timezone.utc)
            content_html = _sanitize_html(obj.get("content", ""))
            defaults = {
                "parent": parent,
                "parent_note_id": parent_note_id,
                "parent_reply": parent_reply,
                "parent_reply_ap_id": parent_reply_ap_id,
                "depth": depth,
                "content_html": content_html,
                "in_reply_to": obj.get("inReplyTo", ""),
                "conversation": obj.get("conversation", ""),
                "published": published,
                "raw": obj,
                **author_fields,
            }
            reply, created = FediReply.objects.update_or_create(
                ap_id=normalize_ap_id(obj.get("id")),
                defaults=defaults,
            )
            log_evt(
                "reply.received",
                ap_type="Create",
                activity_id=activity.get("id"),
                remote_actor=remote_actor_id,
                object_id=reply.ap_id,
                parent_note_id=parent_note_id,
                parent_reply_ap_id=parent_reply_ap_id,
                depth=depth,
                new=created,
            )
            return HttpResponse(status=202)

    if activity_type == "Update":
        obj = activity.get("object")
        if isinstance(obj, dict) and obj.get("type") == "Note":
            _ensure_movie_from_note(obj)
            reply_id = obj.get("id")
            if not reply_id:
                return HttpResponse(status=202)
            reply_id = normalize_ap_id(reply_id)
            try:
                reply = FediReply.objects.get(ap_id=reply_id)
            except FediReply.DoesNotExist:
                parent_note_id = obj.get("inReplyTo")
                if not parent_note_id:
                    return HttpResponse(status=202)
                parent_note_id = normalize_ap_id(parent_note_id)
                parent = _find_activity_by_note_id(parent_note_id)
                if not parent:
                    return HttpResponse(status=202)
                if not remote_actor_id:
                    return HttpResponse(status=202)
                content_html = _sanitize_html(obj.get("content", ""))
                published = parse_datetime(obj.get("published") or "")
                if published is None:
                    published = timezone.now()
                elif published.tzinfo is None:
                    published = published.replace(tzinfo=timezone.utc)
                reply = FediReply.objects.create(
                    ap_id=reply_id,
                    parent=parent,
                    parent_note_id=parent_note_id,
                    author_actor_id=remote_actor_id,
                    content_html=content_html,
                    in_reply_to=obj.get("inReplyTo", ""),
                    conversation=obj.get("conversation", ""),
                    published=published,
                    raw=obj,
                )
            if normalize_ap_id(remote_actor_id or "") != normalize_ap_id(
                reply.author_actor_id or ""
            ):
                log_evt(
                    "reply.update.skipped.bad_actor",
                    ap_type="Update",
                    activity_id=activity.get("id"),
                    remote_actor=remote_actor_id,
                    reply_id=reply.ap_id,
                )
                return HttpResponse(status=202)
            new_content = _sanitize_html(obj.get("content", "") or "")
            updated_remote = parse_datetime(
                obj.get("updated") or activity.get("updated") or ""
            )
            fields = []
            if new_content and new_content != reply.content_html:
                reply.content_html = new_content
                fields.append("content_html")
            if updated_remote:
                if updated_remote.tzinfo is None:
                    updated_remote = updated_remote.replace(tzinfo=timezone.utc)
                reply.updated_remote = updated_remote
                fields.append("updated_remote")
            reply.raw_last_update = obj
            reply.edit_count = (reply.edit_count or 0) + 1
            fields += ["raw_last_update", "edit_count"]
            if fields:
                reply.save(update_fields=fields)
            log_evt(
                "reply.updated",
                ap_type="Update",
                activity_id=activity.get("id"),
                remote_actor=remote_actor_id,
                reply_id=reply.ap_id,
                edit_count=reply.edit_count,
            )
            return HttpResponse(status=202)


    if activity_type == "Delete":
        obj = activity.get("object")
        target_id = _extract_delete_target_id(obj)
        log_evt(
            "reply.delete.received",
            ap_type="Delete",
            activity_id=activity.get("id"),
            remote_actor=remote_actor_id,
            object_id=target_id,
            delete_obj=obj,
        )
        if not target_id:
            log_evt(
                "reply.delete.skipped.no_target",
                ap_type="Delete",
                activity_id=activity.get("id"),
                remote_actor=remote_actor_id,
            )
            return HttpResponse(status=202)
        # Cherche la reply par ap_id (tolérance au slash final)
        reply = None
        try:
            reply = FediReply.objects.get(ap_id=target_id)
            log_evt(
                "reply.delete.lookup",
                ap_type="Delete",
                activity_id=activity.get("id"),
                remote_actor=remote_actor_id,
                lookup_method="direct",
                lookup_val=target_id,
                lookup_found=True,
            )
        except FediReply.DoesNotExist:
            log_evt(
                "reply.delete.lookup",
                ap_type="Delete",
                activity_id=activity.get("id"),
                remote_actor=remote_actor_id,
                lookup_method="direct",
                lookup_val=target_id,
                lookup_found=False,
            )
            alt = target_id.rstrip("/")
            if alt != target_id:
                try:
                    reply = FediReply.objects.get(ap_id=alt)
                    log_evt(
                        "reply.delete.lookup",
                        ap_type="Delete",
                        activity_id=activity.get("id"),
                        remote_actor=remote_actor_id,
                        lookup_method="alt",
                        lookup_val=alt,
                        lookup_found=True,
                    )
                except FediReply.DoesNotExist:
                    log_evt(
                        "reply.delete.lookup",
                        ap_type="Delete",
                        activity_id=activity.get("id"),
                        remote_actor=remote_actor_id,
                        lookup_method="alt",
                        lookup_val=alt,
                        lookup_found=False,
                    )
                    reply = None
            else:
                reply = None
        if not reply:
            # Fallback: compare host+path en ignorant le schéma (http/https)
            parsed = urlparse(target_id)
            host = (parsed.hostname or "").lower()
            path = parsed.path.rstrip("/")
            if host and path:
                candidates = FediReply.objects.filter(ap_id__icontains=host)
                log_evt(
                    "reply.delete.lookup",
                    ap_type="Delete",
                    activity_id=activity.get("id"),
                    remote_actor=remote_actor_id,
                    lookup_method="hostpath",
                    lookup_val=f"{host}{path}",
                    lookup_found=candidates.exists(),
                )
                for cand in candidates:
                    if same_host_path(cand.ap_id, target_id):
                        reply = cand
                        log_evt(
                            "reply.delete.lookup",
                            ap_type="Delete",
                            activity_id=activity.get("id"),
                            remote_actor=remote_actor_id,
                            lookup_method="hostpath_match",
                            lookup_val=cand.ap_id,
                            lookup_found=True,
                        )
                        break
        if not reply:
            log_evt(
                "reply.delete.skipped.not_found",
                ap_type="Delete",
                activity_id=activity.get("id"),
                remote_actor=remote_actor_id,
                object_id=target_id,
            )
            return HttpResponse(status=202)
        # Contrôle d’auteur : actor OU object.attributedTo doivent matcher l’auteur
        actor_url = remote_actor_id or ""
        author_url = reply.author_actor_id or ""
        obj_attrib_url = ""
        if isinstance(obj, dict):
            obj_attrib_url = obj.get("attributedTo") or ""
        authorized = actor_url and (
            same_host_path(actor_url, author_url)
            or (obj_attrib_url and same_host_path(obj_attrib_url, author_url))
        )
        log_evt(
            "reply.delete.auth",
            ap_type="Delete",
            activity_id=activity.get("id"),
            remote_actor=remote_actor_id,
            actor_url=actor_url,
            author_url=author_url,
            obj_attrib_url=obj_attrib_url,
            authorized=bool(authorized),
        )
        if not authorized:
            log_evt(
                "reply.delete.skipped.bad_actor",
                ap_type="Delete",
                activity_id=activity.get("id"),
                remote_actor=remote_actor_id,
                reply_id=reply.ap_id,
                actor_url=actor_url,
                author_url=author_url,
                obj_attrib_url=obj_attrib_url,
            )
            return HttpResponse(status=202)
        # Soft delete
        if not reply.deleted_at:
            reply.deleted_at = timezone.now()
            reply.save(update_fields=["deleted_at"])
        log_evt(
            "reply.deleted",
            ap_type="Delete",
            activity_id=activity.get("id"),
            remote_actor=remote_actor_id,
            object_id=target_id,
            deleted=True,
        )
        return HttpResponse(status=202)

    if activity_type == "Undo":
        obj = activity.get("object", {})  # ActivityPub §6.10 "Undo Activity"
        if isinstance(obj, dict) and obj.get("type") == "Create":
            inner = obj.get("object")
            rid = (
                inner.get("id")
                if isinstance(inner, dict)
                else (inner if isinstance(inner, str) else None)
            )
            if rid:
                rid = normalize_ap_id(rid)
                try:
                    reply = FediReply.objects.get(ap_id=rid)
                except FediReply.DoesNotExist:
                    return HttpResponse(status=202)
                if normalize_ap_id(remote_actor_id or "") != normalize_ap_id(
                    reply.author_actor_id or ""
                ):
                    log_evt(
                        "reply.undo.skipped.bad_actor",
                        ap_type="Undo",
                        activity_id=activity.get("id"),
                        remote_actor=remote_actor_id,
                        reply_id=rid,
                    )
                    return HttpResponse(status=202)
                if not reply.deleted_at:
                    reply.deleted_at = timezone.now()
                    reply.save(update_fields=["deleted_at"])
                log_evt(
                    "reply.deleted.undo_create",
                    ap_type="Undo",
                    activity_id=activity.get("id"),
                    remote_actor=remote_actor_id,
                    reply_id=rid,
                    deleted=True,
                )
                return HttpResponse(status=202)

        rid = obj.get("id") if isinstance(obj, dict) else (
            obj if isinstance(obj, str) else None
        )
        if rid:
            rid = normalize_ap_id(rid)
            try:
                like = FediLike.objects.get(ap_id=rid)
            except FediLike.DoesNotExist:
                try:
                    share = FediShare.objects.get(ap_id=rid)
                except FediShare.DoesNotExist:
                    return HttpResponse(status=202)
                if normalize_ap_id(remote_actor_id or "") != normalize_ap_id(
                    share.actor_id or ""
                ):
                    log_evt(
                        "share.undo.skipped.bad_actor",
                        ap_type="Undo",
                        activity_id=activity.get("id"),
                        remote_actor=remote_actor_id,
                        share_id=rid,
                    )
                    return HttpResponse(status=202)
                share.delete()
                log_evt(
                    "share.deleted.undo",
                    ap_type="Undo",
                    activity_id=activity.get("id"),
                    remote_actor=remote_actor_id,
                    share_id=rid,
                    deleted=True,
                )
                return HttpResponse(status=202)
            else:
                if normalize_ap_id(remote_actor_id or "") != normalize_ap_id(
                    like.actor_id or ""
                ):
                    log_evt(
                        "like.undo.skipped.bad_actor",
                        ap_type="Undo",
                        activity_id=activity.get("id"),
                        remote_actor=remote_actor_id,
                        like_id=rid,
                    )
                    return HttpResponse(status=202)
                like.delete()
                log_evt(
                    "like.deleted.undo",
                    ap_type="Undo",
                    activity_id=activity.get("id"),
                    remote_actor=remote_actor_id,
                    like_id=rid,
                    deleted=True,
                )
    if activity_type == "Accept":
        remote_actor_id = activity.get("actor")
        if remote_actor_id:
            FediFollowing.objects.filter(
                actor=actor, remote_actor_id=remote_actor_id
            ).update(state=FediFollowing.ACCEPTED)
        return HttpResponse(status=202)

    if activity_type == "Follow":
        if not obj_id or not same_host_path(obj_id, actor_url):
            log_evt(
                "follow.skip.not_for_this_actor",
                ap_type="Follow",
                activity_id=activity.get("id"),
                remote_actor=remote_actor_id,
                object_id=obj_id,
                expected=actor_url,
            )
            return HttpResponse(status=202)
        remote_actor = {}
        inbox_url = ""
        shared_inbox = ""
        target_inbox_url = ""
        if remote_actor_id:
            try:
                remote_actor = fetch_actor(remote_actor_id)
            except HttpSignatureError:
                remote_actor = {}
            inbox_url = remote_actor.get("inbox") or ""
            shared_inbox = remote_actor.get("endpoints", {}).get("sharedInbox", "")
            target_inbox_url = inbox_url or shared_inbox
            if not is_moviebuff_actor(remote_actor_id, remote_actor):
                return HttpResponse("Only MovieBuff accounts are supported", status=400)
        if profile.fedi_enabled and remote_actor_id:
            log_evt(
                "follow.received",
                ap_type="Follow",
                activity_id=activity.get("id"),
                remote_actor=remote_actor_id,
                object_id=actor_url,
                follower=remote_actor_id,
                followee=actor_url,
                has_signature="Signature" in request.headers,
                has_digest="Digest" in request.headers,
            )
            follower, _ = FediFollower.objects.get_or_create(
                actor=actor,
                remote_actor_id=remote_actor_id,
                defaults={"inbox": target_inbox_url, "shared_inbox": shared_inbox},
            )
            if inbox_url:
                follower.inbox = inbox_url
            elif target_inbox_url:
                follower.inbox = target_inbox_url
            if shared_inbox:
                follower.shared_inbox = shared_inbox
            follower.state = FediFollower.PENDING
            follower.last_http_status = None
            follower.last_error = ""
            follower.save()
            log_evt("follow.pending", follower_id=follower.id, state="pending")
            follow_id = activity.get("id")
            accept_object = (
                follow_id
                if follow_id
                else {"type": "Follow", "actor": remote_actor_id, "object": actor_url}
            )
            accept = {
                "@context": ["https://www.w3.org/ns/activitystreams"],
                "id": f"{actor_url}/accepts/{uuid.uuid4()}",
                "type": "Accept",
                "actor": ap_actor(actor),
                "object": accept_object,
                "to": [remote_actor_id],
            }
            if target_inbox_url:
                body = json.dumps(accept).encode()
                headers, signing_string = build_signed_headers(actor, target_inbox_url, body)
                log_extra = {}
                if settings.FEDI_LOG_SIGNING_STRING:
                    log_extra["signing_string"] = signing_string[:256]
                log_evt(
                    "accept.build",
                    ap_type="Accept",
                    activity_id=activity.get("id"),
                    actor=actor_url,
                    remote_actor=remote_actor_id,
                    object_id=remote_actor_id,
                    target=target_inbox_url,
                    key_id=f"{actor_url}#main-key",
                    has_digest=True,
                    headers_signed="(request-target) host date digest",
                    **log_extra,
                )
                log_evt("accept.sign", key_id=f"{actor_url}#main-key")
                log_evt(
                    "accept.send.attempt",
                    follower_id=follower.id,
                    target_inbox_url=target_inbox_url,
                    timeout_s=10,
                )
                start = time.monotonic()
                error_class = error_msg = None
                try:
                    resp = requests.post(
                        target_inbox_url, data=body, headers=headers, timeout=10
                    )
                    status_obj = getattr(resp, "status_code", None)
                    status = status_obj if isinstance(status_obj, int) else None
                except Exception as exc:  # pragma: no cover - network errors
                    resp = None
                    status = None
                    error_class = exc.__class__.__name__
                    error_msg = str(exc)
                elapsed_ms = int((time.monotonic() - start) * 1000)
                if resp is None:
                    ok = False
                else:
                    ok = 200 <= resp.status_code < 300
                if status is not None:
                    follower.last_http_status = status
                if ok:
                    new_state = FediFollower.ACCEPTED
                else:
                    new_state = FediFollower.PENDING
                    if resp is not None:
                        follower.last_error = str(getattr(resp, "text", ""))
                state_transition = f"{FediFollower.PENDING}->{new_state}"
                follower.state = new_state
                follower.save()
                log_evt(
                    "accept.send.result",
                    follower_id=follower.id,
                    status=status,
                    ok=ok,
                    elapsed_ms=elapsed_ms,
                    last_http_status=status,
                    state_transition=state_transition,
                    error_type=error_class,
                    error_message=error_msg,
                )
                if new_state == FediFollower.ACCEPTED:
                    try:
                        if getattr(settings, "FEDI_DELIVERY_ASYNC", False) and hasattr(
                            backfill_posts, "delay"
                        ):
                            backfill_posts.delay(follower.id)
                        else:
                            backfill_posts(follower.id)
                    except Exception as exc:  # pragma: no cover - background errors
                        log_evt(
                            "backfill.error",
                            follower_id=follower.id,
                            error=str(exc),
                        )
                if state_transition != f"{FediFollower.PENDING}->{FediFollower.PENDING}":
                    log_evt(
                        "follower.state.change",
                        follower_id=follower.id,
                        from_=FediFollower.PENDING,
                        to=new_state,
                        last_http_status=status,
                    )
            else:
                log_evt(
                    "accept.skipped.no_inbox",
                    follower_id=follower.id,
                    remote_actor=remote_actor_id,
                )
            return HttpResponse(status=202)
        else:
            reject = {
                "@context": ["https://www.w3.org/ns/activitystreams"],
                "type": "Reject",
                "actor": ap_actor(actor),
                "object": activity,
            }
            if remote_actor_id and target_inbox_url:
                post_activity(actor, target_inbox_url, reject)
            return HttpResponse(status=403)
    elif activity_type == "Undo":
        obj = activity.get("object", {})
        if isinstance(obj, dict) and obj.get("type") == "Follow" and obj.get(
            "object"
        ) == actor_url:
            rid = normalize_ap_id(obj.get("actor"))
            qs = FediFollower.objects.filter(
                actor=actor, remote_actor_id=rid
            )
            deleted, _ = qs.delete()
            log_evt(
                "undo.follow.received",
                ap_type="Undo",
                activity_id=activity.get("id"),
                remote_actor=obj.get("actor"),
                object_id=actor_url,
                follower_id=obj.get("actor"),
                deleted=bool(deleted),
            )
            return HttpResponse(status=202)

    return HttpResponse(status=202)



def stream(request):
    """Server-Sent Events stream for live updates."""
    if not getattr(settings, "FEDI_PUSH_UPDATES_ENABLED", False):
        raise Http404()
    response = StreamingHttpResponse(event_stream(), content_type="text/event-stream")
    response["Cache-Control"] = "no-cache"
    return response
