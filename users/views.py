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
)
from django.template.loader import render_to_string
from django.db.models import Count
from django.utils import timezone
from uuid import uuid4
from .forms import RegisterForm
from movies.models import Watched, Watchlist, CustomWatchlist, Movie
from fedi.models import FediActivity, FediReply
from fedi.views import (
    _extract_movie_id,
    _sanitize_html,
    _build_tags,
    TIMELINE_PAGE_SIZE,
    _attachment_url,
)
from fedi.utils import enqueue_fanout
from .models import get_or_create_profile

def home(request):
    return render(request, "users/home.html")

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
        watched_movies = Watched.objects.filter(user=request.user).order_by("-watched_date")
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
    watched_movies = (
        Watched.objects.filter(user=user)
        .select_related("movie")
        .order_by("-watched_date")
    )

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
            mid = (
                _extract_movie_id(obj.get("content"))
                or _extract_movie_id(obj.get("url"))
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
            mid = _extract_movie_id(obj.get("content")) or _extract_movie_id(url)
            movie = movies.get(mid)
            title = movie.title if movie else obj.get("content", "")
            year = movie.release_date.year if movie and movie.release_date else None
            attachment_url = _attachment_url(obj)
            poster = movie.poster_url_small if movie else attachment_url
            content = _sanitize_html(obj.get("content", ""))
            tags = _build_tags(content)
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
                    "headline_href": url,
                    "thumb_url": poster,
                    "body_html": mark_safe(content),
                    "tags": tags,
                    "note_id": note_id,
                    "meta": meta,
                }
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
        "actor": actor.actor_id,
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
        profile.fedi_enabled = bool(request.POST.get("fedi_enabled"))
        profile.fedi_discoverable = bool(request.POST.get("fedi_discoverable"))
        profile.fedi_watchlist = bool(request.POST.get("fedi_watchlist"))
        profile.fedi_watched = bool(request.POST.get("fedi_watched"))
        profile.fedi_rating_review = bool(request.POST.get("fedi_rating_review"))
        profile.save()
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
