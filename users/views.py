from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth import login, authenticate, logout
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.contrib import messages
from django.core.paginator import Paginator
from django.utils.safestring import mark_safe
from django.utils.html import format_html
from django.utils.timesince import timesince
from django.views.decorators.http import require_POST
from django.http import (
    HttpResponseBadRequest,
    HttpResponseForbidden,
    HttpResponseRedirect,
    JsonResponse,
    Http404,
)
from django.template.loader import render_to_string
from django.db.models import Count
from django.utils import timezone
from uuid import uuid4
from hashlib import md5
from .forms import RegisterForm
from movies.models import Watchlist, CustomWatchlist, Movie
from movies.selectors import watched_films
from fedi.models import (
    FediActivity,
    FediReply,
    FediFollower,
    FediFollowing,
    FediRemoteActor,
)
from django.urls import reverse
from django.conf import settings
from urllib.parse import urlparse
from fedi.views import (
    _sanitize_html,
    TIMELINE_PAGE_SIZE,
    _attachment_url,
)
from fedi.utils_remote import (
    local_movie_id,
    local_movie_id_in,
    localize_movie_links,
)
from fedi.utils import enqueue_fanout, ap_actor
from fedi.selectors import follow_counts, follow_panel
from fedi.services.webfinger import discover_actor
from .models import get_or_create_profile

def home(request):
    """Show the landing page, or the dashboard to whoever is already signed in."""
    # The installed app starts at "/", so this is also what opens it on the
    # dashboard instead of on the pitch for a site the reader has already joined.
    if request.user.is_authenticated:
        return redirect("dashboard")
    return render(request, "users/home.html")


def _parse_actor_handle(iri: str, username: str | None = None) -> tuple[str, str]:
    """Return ``(username, host)`` extracted from an actor IRI."""
    url = urlparse(iri)
    host = url.hostname or ""
    if not username:
        path = url.path.strip("/")
        if path.startswith("@"):  # e.g. /@alice
            username = path[1:].split("/", 1)[0]
        elif "/" in path:
            username = path.split("/")[-1]
        else:
            username = path
        if "users" in path:
            username = path.split("users/")[-1].split("/", 1)[0]
    return username or "", host


def search_profiles(request):
    query = request.GET.get("q", "")
    if not query.startswith("@"):
        return redirect("search_movies")

    handle = query[1:]
    if "@" in handle:
        username, host = handle.split("@", 1)
    else:
        username, host = handle, None

    act_domain = settings.ACTIVITYPUB_DOMAIN
    local_domain = (
        urlparse(act_domain).hostname
        or act_domain
        or urlparse(settings.DOMAIN_NAME).hostname
        or request.get_host().split(":")[0]
    )

    results = []

    # --- Local profiles ----------------------------------------------------
    if host is None or host.lower() == (local_domain or "").lower():
        qs = User.objects.all()
        if username:
            qs = qs.filter(username__icontains=username)
        for user in qs:
            actor = getattr(user, "fediactor", None)
            followers = following = 0
            if actor:
                followers = FediFollower.objects.filter(
                    actor=actor, state=FediFollower.ACCEPTED
                ).count()
                following = FediFollowing.objects.filter(
                    actor=actor, state=FediFollowing.ACCEPTED
                ).count()
            profile = get_or_create_profile(user)
            avatar_url = profile.avatar_url or ""
            if not avatar_url:
                email_hash = md5((user.email or "").lower().encode("utf-8")).hexdigest()
                avatar_url = (
                    f"{settings.GRAVATAR_AVATAR_ENDPOINT}{email_hash}?{settings.GRAVATAR_AVATAR_PARAMS}"
                )
            results.append(
                {
                    "username": user.username,
                    "display_name": user.username,
                    "avatar_url": avatar_url,
                    "description": "",
                    "followers": followers,
                    "following": following,
                    "url": reverse("user_profile_legacy", args=[user.username]),
                    "handle": f"@{user.username}@{local_domain}",
                    "is_local": True,
                }
            )

    # --- Remote profiles ---------------------------------------------------
    if host is None or host.lower() != (local_domain or "").lower():
        remote = {}

        ff_qs = FediFollower.objects.all()
        if username:
            ff_qs = ff_qs.filter(remote_actor_id__icontains=username)
        if host:
            ff_qs = ff_qs.filter(remote_actor_id__icontains=host)
        for fol in ff_qs:
            uname, hst = _parse_actor_handle(fol.remote_actor_id)
            if hst.lower() == (local_domain or "").lower():
                continue
            remote[fol.remote_actor_id] = {
                "username": uname,
                "host": hst,
                "display_name": fol.display_name or uname,
                "avatar_url": fol.avatar_url,
                "profile_url": fol.remote_actor_id,
            }

        fo_qs = FediFollowing.objects.all()
        if username:
            fo_qs = fo_qs.filter(remote_actor_id__icontains=username)
        if host:
            fo_qs = fo_qs.filter(remote_actor_id__icontains=host)
        for fo in fo_qs:
            if fo.remote_actor_id not in remote:
                uname, hst = _parse_actor_handle(fo.remote_actor_id)
                if hst.lower() == (local_domain or "").lower():
                    continue
                remote[fo.remote_actor_id] = {
                    "username": uname,
                    "host": hst,
                    "display_name": uname,
                    "avatar_url": "",
                    "profile_url": fo.remote_actor_id,
                }

        rp_qs = FediReply.objects.all()
        if username:
            rp_qs = rp_qs.filter(author_username__icontains=username)
        if host:
            rp_qs = rp_qs.filter(author_actor_id__icontains=host)
        for r in rp_qs.values(
            "author_actor_id",
            "author_username",
            "author_display_name",
            "author_avatar_url",
            "author_profile_url",
        ):
            act_id = r["author_actor_id"]
            uname, hst = _parse_actor_handle(act_id, r["author_username"])
            if hst.lower() == (local_domain or "").lower():
                continue
            data = remote.setdefault(
                act_id,
                {
                    "username": uname,
                    "host": hst,
                    "display_name": r["author_display_name"] or uname,
                    "avatar_url": r["author_avatar_url"],
                    "profile_url": r["author_profile_url"] or act_id,
                },
            )
            if not data.get("avatar_url"):
                data["avatar_url"] = r["author_avatar_url"]
            if data["display_name"] == data["username"]:
                data["display_name"] = r["author_display_name"] or data["display_name"]
            if not data.get("profile_url"):
                data["profile_url"] = r["author_profile_url"] or act_id

        for actor_id, data in remote.items():
            if username and username.lower() not in data["username"].lower():
                continue
            if host and host.lower() != data["host"].lower():
                continue
            if data["host"].lower() == (local_domain or "").lower():
                continue
            followers = FediFollowing.objects.filter(remote_actor_id=actor_id).count()
            following = FediFollower.objects.filter(remote_actor_id=actor_id).count()
            local_url = reverse(
                "remote_profile", args=[data["host"], data["username"]]
            )
            results.append(
                {
                    "username": data["username"],
                    "display_name": data["display_name"],
                    "avatar_url": data["avatar_url"],
                    "description": data["display_name"],
                    "followers": followers,
                    "following": following,
                    "url": local_url,
                    "handle": f"@{data['username']}@{data['host']}",
                    "is_local": False,
                }
            )

    # Discover remote actor via WebFinger when no local data exist
    if not results and username and host:
        try:
            actor_id, actor_data, display_name, avatar_url = discover_actor(
                username, host
            )
        except Http404:
            actor_id = None
        if actor_id:
            discovered_host = urlparse(actor_id).hostname or host
            FediRemoteActor.objects.update_or_create(
                id=actor_id,
                defaults={
                    "username": username,
                    "display_name": display_name or username,
                    "avatar_url": avatar_url,
                    "host": discovered_host,
                },
            )
            results.append(
                {
                    "username": username,
                    "display_name": display_name or username,
                    "avatar_url": avatar_url,
                    "description": display_name or "",
                    "followers": 0,
                    "following": 0,
                    "url": reverse(
                        "remote_profile", args=[discovered_host, username]
                    ),
                    "handle": f"@{username}@{discovered_host}",
                    "is_local": False,
                }
            )

    return render(
        request, "users/profile_search_results.html", {"results": results, "query": query}
    )

def register(request):
    if request.method == "POST":
        form = RegisterForm(request.POST)
        if form.is_valid():
            form.save()
            return redirect("login")
    else:
        form = RegisterForm()
    return render(request, "users/register.html", {"form": form})

@login_required
def dashboard(request):
    """Dashboard with local tabs for watchlist and watched movies."""
    tab = request.GET.get("tab", "watchlist")
    page_number = request.GET.get("page")

    if tab == "watched":
        watched_movies = watched_films(request.user)
        paginator = Paginator(watched_movies, 12)
        page_obj = paginator.get_page(page_number)
    else:
        watchlist_movies = Watchlist.objects.filter(user=request.user).order_by("-added_date")
        paginator = Paginator(watchlist_movies, 12)
        page_obj = paginator.get_page(page_number)
        custom_watchlists = CustomWatchlist.objects.filter(users=request.user).order_by("name")

    if request.headers.get("x-requested-with") == "XMLHttpRequest":
        html = render_to_string(
            "users/components/poster_card_list.html",
            {"page_obj": page_obj},
            request=request,
        )
        next_url = None
        if page_obj.has_next():
            next_url = f"{request.path}?tab={tab}&page={page_obj.next_page_number}"
        return JsonResponse({"html": html, "next_url": next_url})

    context = {"page_obj": page_obj, "active_tab": tab}
    if tab == "watchlist":
        context["custom_watchlists"] = custom_watchlists
    return render(request, "users/dashboard.html", context)

def user_profile(request, username):
    user = get_object_or_404(User, username=username)
    tab = request.GET.get("tab", "watchlist")
    watchlist_movies = (
        Watchlist.objects.filter(user=user)
        .select_related("movie")
        .order_by("-added_date")
    )
    watched_movies = watched_films(user)

    activities = []
    page_obj = None
    if tab == "activity":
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
        qs = qs.order_by("-created_at").values("payload", "created_at", "visibility")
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
        for act in page_obj.object_list:
            obj = act["payload"].get("object", {})
            mid = local_movie_id_in(obj.get("content")) or local_movie_id(
                obj.get("url")
            )
            if mid:
                movie_ids.append(mid)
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
        for act in page_obj.object_list:
            obj = act["payload"].get("object", {})
            url = obj.get("url")
            note_id = obj.get("id")
            mid = local_movie_id_in(obj.get("content")) or local_movie_id(url)
            movie = movies.get(mid)
            movie_page = reverse("movie_details", args=[movie.id]) if movie else ""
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
            content = localize_movie_links(
                "<br>".join([p for p in parts if p]), movie_page
            )
            created = act["created_at"]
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
                    "note_id": note_id,
                    "meta": meta,
                }
            )
    delete_activity_url = (
        reverse("delete_activity", args=[user.username])
        if request.user.is_authenticated and request.user == user
        else None
    )

    target_actor = getattr(user, "fediactor", None)
    follow = follow_panel(
        request.user,
        getattr(target_actor, "actor_id", ""),
        follow_url=reverse("follow_user", args=[user.username]),
        unfollow_url=reverse("unfollow_user", args=[user.username]),
        state_url=reverse("follow_state_user", args=[user.username]),
        handle=f"@{user.username}",
    )

    return render(
        request,
        "users/user_profile.html",
        {
            "profile_user": user,
            "watchlist_movies": watchlist_movies,
            "watched_movies": watched_movies,
            "activities": activities,
            "page_obj": page_obj,
            "active_tab": tab,
            "delete_activity_url": delete_activity_url,
            "follow": follow,
            "follow_counts": follow_counts(
                target_actor,
                include_pending=request.user.is_authenticated and request.user == user,
            ),
        },
    )


@require_POST
@login_required
def delete_activity(request, username):
    if request.user.username != username:
        return HttpResponseForbidden()

    actor = getattr(request.user, "fediactor", None)
    note_id = request.POST.get("note_id")
    if not actor or not note_id:
        return HttpResponseBadRequest("Missing actor or note_id")

    qs = actor.activities.filter(
        payload__object__id=note_id, type__in=["Create", "Update"]
    )
    qs.update(deleted_at=timezone.now(), visibility="deleted")

    profile = get_or_create_profile(request.user)
    if not profile.fedi_enabled:
        messages.success(request, "Activity deleted.")
        return HttpResponseRedirect(request.META.get("HTTP_REFERER", "/"))

    delete_payload = {
        "@context": ["https://www.w3.org/ns/activitystreams"],
        "id": f"{actor.actor_id}/activities/{uuid4()}",
        "type": "Delete",
        "actor": ap_actor(actor),
        "object": note_id,
        "to": ["https://www.w3.org/ns/activitystreams#Public"],
        "cc": [actor.followers_url],
    }

    delete_act = FediActivity.objects.create(
        actor=actor,
        ap_id=delete_payload["id"],
        type="Delete",
        payload=delete_payload,
        visibility="public",
    )

    enqueue_fanout(delete_act)

    messages.success(request, "Activity deleted and federated.")
    return HttpResponseRedirect(request.META.get("HTTP_REFERER", "/"))


@login_required
def settings_view(request):
    profile = get_or_create_profile(request.user)
    if request.method == "POST":
        updated_fields = []
        # --- Federation settings -----------------------------------------
        for field in [
            "fedi_enabled",
            "fedi_discoverable",
            "fedi_watchlist",
            "fedi_watched",
            "fedi_rating_review",
        ]:
            if field in request.POST:
                setattr(profile, field, bool(request.POST.get(field)))
                updated_fields.append(field)
        # --- Gravatar ----------------------------------------------------
        if "gravatar_slug" in request.POST:
            slug = request.POST.get("gravatar_slug", "").strip()
            if profile.gravatar_slug != slug:
                profile.gravatar_slug = slug or None
                updated_fields.append("gravatar_slug")
                if slug:
                    if profile.update_avatar_from_gravatar():
                        messages.success(request, "Avatar updated from Gravatar")
                    else:
                        messages.error(
                            request, "Could not fetch Gravatar profile"
                        )
        if updated_fields:
            profile.save(update_fields=updated_fields)
        messages.success(request, "Settings saved")
        return redirect("settings")
    return render(
        request,
        "users/settings.html",
        {"profile": profile, "tab": request.GET.get("tab", "account")},
    )

def logout_view(request):
    logout(request)
    return redirect('login')
