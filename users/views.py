from urllib.parse import urlparse
from uuid import uuid4

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import logout
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Count
from django.http import (
    Http404,
    HttpResponseBadRequest,
    HttpResponseForbidden,
    HttpResponseRedirect,
)
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.functional import SimpleLazyObject
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext as _
from django.utils.translation import ngettext
from django.views.decorators.http import require_POST

from fedi.actors.services import accept_every_request
from fedi.audience import Visibility, addressed_as, standing_for
from fedi.cards import LIST, build_card, local_author
from fedi.list_cards import list_previews
from fedi.models import (
    FediActivity,
    FediFollower,
    FediFollowing,
    FediRemoteActor,
    FediReply,
)
from fedi.selectors import (
    account_controls,
    follow_counts,
    follow_panel,
    newest_per_note,
    reactions_for,
    replies_under,
)
from fedi.services.domains import is_suspended
from fedi.services.notes import tell_who_reacted
from fedi.services.replies import withdraw_reply
from fedi.services.webfinger import ServerUnreachable, discover_actor
from fedi.spoilers import guard
from fedi.utils import AP_CONTEXT, ap_actor, enqueue_fanout, normalize_ap_id
from fedi.utils_actor import actor_of
from fedi.utils_remote import (
    local_movie_id,
    local_movie_id_in,
    peer_link,
    remote_profile_url,
)
from fedi.views import TIMELINE_PAGE_SIZE, acting_actor, may_discover, too_many_looked_up
from lists.selectors import lists_on_profile, lists_shared_with
from moviebuff.calendar import AGENDA, agenda, entries, month_grid, reading, window
from moviebuff.calendar_freshness import queue_warm
from moviebuff.countries import (
    COUNTRIES,
    country_name,
    forget_served_countries,
    reference_country,
)
from moviebuff.facts import flag
from moviebuff.pagination import page_of, paged_render
from moviebuff.shelves import (
    ACTIVITY,
    POSTERS_PER_PAGE,
    WATCHED,
    WATCHING,
    WATCHLIST,
    read_shelf,
    shelf_view,
    watched_cards,
    watching_cards,
    watchlist_cards,
)
from moviebuff.throttle import client_address, within_rolling_budget
from moviebuff.visibility import narrowed, visible_to
from movies.models import Movie, Watchlist
from movies.selectors import watched_movies
from tv.selectors import watched_shows, watching_shows, watchlist_shows

from .forms import DefaultVisibilityForm, ProfileForm, RegisterForm
from .models import Appearance, UserProfile, get_or_create_profile
from .services import ask_to_join
from .views_two_factor import security_panel


def home(request):
    """Show the landing page, or the feed to whoever is already signed in."""
    # The installed app starts at "/", so this is also what opens it — never on
    # the pitch for a site the reader has already joined. It opens on what the
    # accounts they follow have watched rather than on their own page: their own
    # page holds what they wrote themselves, which is the one thing they have
    # already read, and the bar reaches it in one tap from anywhere.
    if request.user.is_authenticated:
        return redirect("subscribed_timeline")
    return render(request, "users/home.html")


def _parse_actor_handle(iri: str, username: str | None = None) -> tuple[str, str]:
    """Return ``(username, host)`` extracted from an actor IRI."""
    url = urlparse(iri)
    host = url.hostname or ""
    if not username:
        path = url.path.strip("/")
        if path.startswith("@"):  # e.g. /@alice, and /@alice@host on Takahē
            username = path[1:].split("/", 1)[0]
        elif "/" in path:
            username = path.split("/")[-1]
        else:
            username = path
        if "users" in path:
            username = path.split("users/")[-1].split("/", 1)[0]
    return _bare(username), host


def _bare(username: str | None) -> str:
    """A name with no host on the end of it.

    Some servers — Takahē, and so every NeoDB instance — write an actor's
    address as ``/@alice@their.host/``, the whole handle in one path segment.
    Read as a name, that gives ``alice@their.host``, and a link built from it
    asks this server for ``/remote/their.host/alice@their.host``, which is
    nobody. No fediverse name may hold an ``@``, so anything from the first one
    onwards belongs to the host and not to the person.
    """
    return (username or "").split("@", 1)[0]


def search_profiles(request, query=None):
    """Find accounts, here and on other servers, by handle.

    Reached only through :func:`moviebuff.search.search`, which decides that a
    query beginning with @ is about people rather than the catalogue and hands
    the words it decided on over with it.
    """
    if query is None:
        query = (request.GET.get("q") or "").strip()
    if not query.startswith("@"):
        return redirect("search")

    handle = query[1:].strip()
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
            results.append(
                {
                    "username": user.username,
                    "display_name": profile.name,
                    # Whatever the member set, and nothing when they set
                    # nothing: the row falls back to the same drawn placeholder
                    # their own page uses. It used to fall back to Gravatar,
                    # keyed on a hash of their address — which handed that hash
                    # to a third party for every stranger who searched, on
                    # behalf of members who had never asked for a picture.
                    "avatar_url": profile.avatar_url or "",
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
            if is_suspended(actor_id):
                continue
            if username and username.lower() not in data["username"].lower():
                continue
            if host and host.lower() != data["host"].lower():
                continue
            if data["host"].lower() == (local_domain or "").lower():
                continue
            local_url = remote_profile_url(data["host"], data["username"])
            results.append(
                {
                    "username": data["username"],
                    "display_name": data["display_name"],
                    "avatar_url": peer_link(data["avatar_url"]),
                    "description": data["display_name"],
                    # No count, because this server has no way to know one. What
                    # stood here was how many rows here name that account, and
                    # an account with two thousand followers on its own server
                    # was announced as having one — which reads as a dead
                    # account rather than as an answer we do not have. The
                    # figure their server publishes is a walk to fetch, and a
                    # page of results would be a walk per row.
                    "url": local_url,
                    "handle": f"@{data['username']}@{data['host']}",
                    "is_local": False,
                }
            )

    # Discover remote actor via WebFinger when no local data exist
    unreachable = ""
    if not results and username and host:
        if not may_discover(request):
            return too_many_looked_up(request)
        try:
            actor_id, actor_data, display_name, avatar_url = discover_actor(username, host)
        except ServerUnreachable:
            # The account may well be there; the server that would say so is
            # not answering. Reporting that nobody was found would be this
            # server putting words in another one's mouth.
            unreachable = host
            actor_id = None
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
                    "url": remote_profile_url(discovered_host, username),
                    "handle": f"@{username}@{discovered_host}",
                    "is_local": False,
                }
            )

    return render(
        request,
        "users/profile_search_results.html",
        {"results": results, "query": query, "unreachable": unreachable},
    )


# Sign-ups one address may send in an hour: a household signing up together, and
# far short of a script reserving every name worth having.
SIGN_UPS_PER_HOUR = 5


def register(request):
    """Make an account, ask a moderator for one, or say that nobody can, per the server's mode."""
    mode = settings.REGISTRATION_MODE
    if mode == "closed":
        return render(request, "users/register.html", {"closed": True})
    approval = mode == "approval"
    form = RegisterForm(request.POST or None, asks_why=approval)
    if request.method == "POST" and form.is_valid():
        if not within_rolling_budget(
            "users:sign-up", client_address(request), SIGN_UPS_PER_HOUR, window=3600
        ):
            messages.error(
                request, _("That is a lot of sign-ups from one place in an hour. Try again later.")
            )
            context = {"form": form, "approval": approval}
            return render(request, "users/register.html", context, status=429)
        if not approval:
            form.save()
            return redirect("login")
        try:
            with transaction.atomic():
                ask_to_join(
                    username=form.cleaned_data["username"],
                    email=form.cleaned_data["email"],
                    raw_password=form.cleaned_data["password1"],
                    note=form.cleaned_data["note"],
                    terms_accepted_at=timezone.now(),
                )
        except (ValidationError, IntegrityError) as err:
            # Asked for by another request between the form's check and this one.
            if isinstance(err, ValidationError) and "username" not in err.message_dict:
                raise
            form.add_error("username", User._meta.get_field("username").error_messages["unique"])
            return render(request, "users/register.html", {"form": form, "approval": approval})
        messages.success(
            request,
            _("Thank you. You can sign in as soon as a moderator accepts your account."),
        )
        return redirect("login")
    return render(request, "users/register.html", {"form": form, "approval": approval})


@login_required
def my_movies(request):
    """Send whoever is signed in to their own page.

    There is one page of somebody's movies, and it is the page their followers
    read. This address exists because the things that have to name it before
    they know who is asking — the launcher shortcut, where signing in lands, the
    way back from a page that is not there — cannot spell out a username.
    """
    return redirect("actor", username=request.user.username)


# What a page of somebody's movies is read by, in the order it is read. The same
# four everywhere: on your own page, on another member's, and — for the three
# a remote server can tell us about — on an account from anywhere else.
PROFILE_TABS = ("activity", "watching", "watched", "watchlist", "lists", "calendar")

# The tabs only the person whose page it is may read. A calendar is built from
# somebody's shelves and read in the country they set, and both of those are
# theirs. Enforced here and not in the template: hiding a tab is decoration, and
# the remote profile does not clamp ?tab= at all. Lists are not among them: each
# says who may read it, and the tab shows a visitor the ones they may.
OWNER_TABS = ("calendar",)

# The tabs that draw a shelf rather than a feed, and what fills each. Kept as a
# map so that adding a fourth shelf is a line here rather than a branch in the
# view.
_SHELF_READERS = {
    WATCHING: watching_cards,
    WATCHED: watched_cards,
    WATCHLIST: watchlist_cards,
}
SHELF_TABS = tuple(_SHELF_READERS)


def _profile_activities(actor, *, visible):
    """Return what ``actor`` has posted that the reader is allowed to see.

    ``visible`` is :func:`moviebuff.visibility.visible_to` for that reader.
    """
    if not actor:
        return FediActivity.objects.none()
    qs = actor.activities.filter(
        type__in=["Create", "Update"],
        payload__object__type="Note",
        # An answer belongs under what it answers, not on a page of films
        # somebody watched, where it would sit with nothing to answer.
        payload__object__inReplyTo__isnull=True,
        deleted_at__isnull=True,
    )
    return narrowed(qs, visible)


def _profile_counts(user, actor, *, viewer, visible, known=None) -> dict:
    """Return how much there is to read under each tab of ``user``'s page.

    Only the strip of tabs reads these, and a scroll asking for twelve more
    posters draws no strip — so the caller hands the whole dict over unrun, and
    a continuation pays for none of it.

    Whatever drawing the open tab already worked out is passed in as ``known``
    rather than asked for a second time: the paginator has just counted the
    watchlist it is showing, and the feed has just walked every note to drop the
    ones it had seen.
    """
    known = known or {}
    counts = {}
    if "activity" in known:
        counts["activity"] = known["activity"]
    else:
        # An edit posts a second activity about the same note, so what is
        # counted is the notes, not the activities — the same thing the feed
        # itself shows when it draws one card per note.
        counts["activity"] = newest_per_note(_profile_activities(actor, visible=visible)).count()
    for key, query in (
        # Watched and watchlist each count a member's films and their shows
        # together — one page holds both, so one number does. Watching holds only
        # series: a film has no middle to be in.
        ("watching", lambda: len(watching_shows(user, visible))),
        (
            "watched",
            lambda: watched_movies(user, visible).count() + len(watched_shows(user, visible)),
        ),
        (
            "watchlist",
            lambda: (
                narrowed(Watchlist.objects.live(), visible).filter(user=user).count()
                + len(watchlist_shows(user, visible))
            ),
        ),
        ("lists", lambda: _lists_count(user, viewer)),
    ):
        counts[key] = known[key] if key in known else query()
    return counts


def _lists_count(user, viewer) -> int:
    """How many lists the tab holds for ``viewer``: those they may read, and on
    their own page the ones shared with them too."""
    count = lists_on_profile(user, viewer).count()
    if viewer == user:
        count += lists_shared_with(user).count()
    return count


def _activity_page(request, actor, *, visible, shelf: str = ""):
    """Return one page of what an account posted, as the cards that draw it.

    ``shelf`` narrows it to the entries that put something on one shelf, which is
    what the Activity view of a shelf shows: the same notes the grid above was
    built from, in the order they were written rather than the order they are
    kept in.
    """
    qs = newest_per_note(_profile_activities(actor, visible=visible))
    if shelf:
        qs = qs.filter(action=shelf)
    page_obj, next_page_url = page_of(
        request,
        qs.order_by("-created_at").values("payload", "created_at", "visibility"),
        TIMELINE_PAGE_SIZE,
    )

    movie_ids = []
    note_ids = []
    for act in page_obj.object_list:
        obj = act["payload"].get("object", {})
        mid = local_movie_id_in(obj.get("content")) or local_movie_id(obj.get("url"))
        if mid:
            movie_ids.append(mid)
        note_id = obj.get("id")
        if note_id:
            note_ids.append(note_id)
    movies = Movie.objects.in_bulk(movie_ids)
    reply_counts = {
        r["parent_note_id"]: r["c"]
        for r in FediReply.objects.readable_by(actor_of(request.user))
        .filter(parent_note_id__in=note_ids, deleted_at__isnull=True)
        .values("parent_note_id")
        .annotate(c=Count("id"))
    }

    owner = getattr(actor, "user", None)
    owner_profile = getattr(owner, "userprofile", None)
    author = local_author(
        getattr(owner, "username", ""),
        display_name=getattr(owner_profile, "display_name", "") or "",
        avatar=getattr(owner_profile, "avatar_url", "") or "",
    )
    viewer = acting_actor(request)
    threads = replies_under(note_ids, viewer, reader=actor_of(request.user))
    reactions = reactions_for(note_ids, viewer)
    lists = list_previews(("", act["payload"].get("object", {})) for act in page_obj.object_list)
    activities = []
    for act in page_obj.object_list:
        obj = act["payload"].get("object", {})
        mid = local_movie_id_in(obj.get("content")) or local_movie_id(obj.get("url"))
        activities.append(
            build_card(
                obj,
                movie=movies.get(mid),
                created=act["created_at"],
                replies=reply_counts.get(obj.get("id"), 0),
                thread=threads.get(obj.get("id")),
                visibility=act["visibility"],
                author=author,
                reactions=reactions.get(obj.get("id")),
                list_preview=lists.get(("", normalize_ap_id(obj.get("id") or ""))),
            )
        )
    guard(activities, request.user)
    return page_obj, next_page_url, activities


def user_profile(request, username):
    user = get_object_or_404(User, username=username)
    actor = getattr(user, "fediactor", None)
    tab = request.GET.get("tab", "activity")
    if tab not in PROFILE_TABS:
        tab = "activity"
    is_owner = request.user.is_authenticated and request.user == user
    controls = account_controls(request.user, getattr(actor, "actor_id", ""))
    if (tab in OWNER_TABS and not is_owner) or controls["apart"]:
        tab = "activity"
    # What of this member's entries the reader may see, asked once for the page:
    # none, while a block stands between the two, whoever made it.
    visible = () if controls["apart"] else visible_to(request.user, user)

    activities = []
    page_obj = None
    next_page_url = ""
    shelf = None
    calendar = None
    shared_lists = []
    fragment = "users/components/poster_card_list.html"
    # What drawing this tab worked out along the way, so the strip of tabs above
    # it does not go and ask the database the same question over again.
    known_counts = {}

    # Who may read each list or card the page draws. Unlisted promises to keep
    # them out of search engines, and a profile is open to them.
    drawn = ()

    if tab in SHELF_TABS and shelf_view(request, tab)["view"] == ACTIVITY:
        shelf = shelf_view(request, tab)
        fragment = "moviebuff/partials/activity_feed.html"
        page_obj, next_page_url, activities = _activity_page(
            request, actor, visible=visible, shelf=tab
        )
        drawn = (act["visibility"] for act in page_obj.object_list)
    elif tab in SHELF_TABS:
        read = _SHELF_READERS[tab]
        cards, shelf = read_shelf(request, tab, read(user, visible))
        # The tab above names the shelf, so it counts the shelf — not the part
        # of it left by whatever the reader narrowed it to.
        known_counts[tab] = shelf["holds"]
        page_obj, next_page_url = page_of(request, cards, POSTERS_PER_PAGE)
    elif tab == "calendar":
        fragment, page_obj, next_page_url, calendar = _calendar_page(request, user)
    elif tab == "lists":
        fragment = "lists/components/list_rows.html"
        page_obj, next_page_url = page_of(
            request, lists_on_profile(user, request.user), POSTERS_PER_PAGE
        )
        # Somebody else's lists this member was given a place on, under their
        # own: read on the first screenful only, which is where the heading is.
        if is_owner and not page_obj.has_previous():
            shared_lists = list(lists_shared_with(user))
        known_counts["lists"] = page_obj.paginator.count + len(shared_lists)
        drawn = (lst.visibility for lst in page_obj.object_list)
    else:
        fragment = "moviebuff/partials/activity_feed.html"
        page_obj, next_page_url, activities = _activity_page(request, actor, visible=visible)
        # The paginator has just counted the rows it is showing a slice of, and
        # counting them is all the number above the tab is.
        known_counts["activity"] = page_obj.paginator.count
        drawn = (act["visibility"] for act in page_obj.object_list)
    delete_activity_url = reverse("delete_activity", args=[user.username]) if is_owner else None

    follow = follow_panel(
        request.user,
        getattr(actor, "actor_id", ""),
        follow_url=reverse("follow_user", args=[user.username]),
        unfollow_url=reverse("unfollow_user", args=[user.username]),
        state_url=reverse("follow_state_user", args=[user.username]),
        handle=f"@{user.username}",
    )

    response = paged_render(
        request,
        "users/user_profile.html",
        fragment,
        {
            "profile_user": user,
            "is_owner": is_owner,
            "activities": activities,
            "page_obj": page_obj,
            "next_page_url": next_page_url,
            "active_tab": tab,
            "shelf": shelf,
            "calendar": calendar,
            "shared_lists": shared_lists,
            "counts": SimpleLazyObject(
                lambda: _profile_counts(
                    user,
                    actor,
                    viewer=request.user,
                    visible=visible,
                    known=known_counts,
                )
            ),
            "delete_activity_url": delete_activity_url,
            "follow": follow,
            "controls": controls,
            "follow_counts": follow_counts(actor, include_pending=is_owner),
        },
    )
    if any(visibility != Visibility.PUBLIC for visibility in drawn):
        response["X-Robots-Tag"] = "noindex"
    return response


def _calendar_page(request, user):
    """One reading of a member's release calendar, and what draws it."""
    how = reading(request, timezone.localdate())
    how["country"] = reference_country(
        get_or_create_profile(user), getattr(request, "LANGUAGE_CODE", "")
    )
    how["flag"] = flag(how["country"])
    how["country_name"] = country_name(how["country"])
    # Says that somebody is looking, at most twice an hour. Asking TMDB is the
    # warmer's job and happens on a worker; this costs one cache write.
    queue_warm(user)
    found = entries(user, how=how, country=how["country"])
    how["holds"] = len(found)
    if how["shows_month"]:
        # No paging and no continuation: a month is a month, and it is reached
        # through the three links above it rather than by scrolling.
        how["grid"] = month_grid(found, how)
        how["holds_month"] = how["grid"]["holds"]
    if not how["shows_agenda"]:
        return "users/components/calendar_month.html", None, "", how
    # Held to the agenda's own window. Both shapes are drawn when the address
    # names neither, so the fetch above covered the grid's weeks too, and some
    # of them are further back than an agenda ever opens.
    starts, ends = window(how, view=AGENDA)
    rolling = [entry for entry in found if starts <= entry["day"] <= ends]
    how["holds_agenda"] = len(rolling)
    page_obj, next_page_url, how["entries"] = agenda(request, rolling, today=how["today"])
    # The only shape that pages, so the only one a continuation can ask for.
    return "users/components/calendar_agenda.html", page_obj, next_page_url, how


@require_POST
@login_required
def delete_activity(request, username):
    if request.user.username != username:
        return HttpResponseForbidden()

    actor = getattr(request.user, "fediactor", None)
    note_id = request.POST.get("note_id")
    if not actor or not note_id:
        return HttpResponseBadRequest("Missing actor or note_id")

    # An answer of theirs is taken back the way an answer is: tombstoned in its
    # thread, and the Delete sent to whoever it named.
    answer = FediReply.objects.filter(
        ap_id=normalize_ap_id(note_id), author_actor_id=actor.actor_id
    ).first()
    if answer is not None:
        withdraw_reply(actor, answer)
        messages.success(request, _("Activity deleted and federated."))
        return HttpResponseRedirect(request.META.get("HTTP_REFERER", "/"))

    qs = actor.activities.filter(payload__object__id=note_id, type__in=["Create", "Update"])
    # A list's post stands while the list does: deleting the list is what takes it down.
    if qs.filter(action=LIST).exists():
        messages.error(request, _("This post is a list's: delete the list to take it down."))
        return HttpResponseRedirect(request.META.get("HTTP_REFERER", "/"))
    # The Delete is said to whoever the post was for and whoever reacted to it,
    # and to nobody else.
    standing = qs.order_by("-created_at").values_list("visibility", flat=True).first()
    visibility = standing_for(standing or "")
    qs.update(deleted_at=timezone.now())

    # See ``fedi.services.notes.withdraw_note``: nothing goes on pointing at a
    # post this server has stopped serving.
    from notifications import services as notify

    notify.forget_post(note_id)

    profile = get_or_create_profile(request.user)
    if not profile.fedi_enabled:
        messages.success(request, _("Activity deleted."))
        return HttpResponseRedirect(request.META.get("HTTP_REFERER", "/"))

    delete_payload = {
        "@context": AP_CONTEXT,
        "id": f"{actor.actor_id}/activities/{uuid4()}",
        "type": "Delete",
        "actor": ap_actor(actor),
        "object": note_id,
        **addressed_as(visibility, actor.followers_url),
    }

    delete_act = FediActivity.objects.create(
        actor=actor,
        ap_id=delete_payload["id"],
        type="Delete",
        payload=delete_payload,
        visibility=visibility,
    )

    enqueue_fanout(delete_act)
    # Only for a post of theirs: the reactions on somebody else's are not
    # this member's to send anything about.
    if standing is not None:
        tell_who_reacted(delete_act, note_id)

    messages.success(request, _("Activity deleted and federated."))
    return HttpResponseRedirect(request.META.get("HTTP_REFERER", "/"))


SETTINGS_TABS = (
    "account",
    "federation",
    "notifications",
    "import",
    "connections",
    "privacy",
    "blocks",
    "security",
)


def set_language_cookie(response, language):
    """Carry a language choice in the cookie, so it survives signing out.

    A member's profile is the durable record, but it is unreadable to a visitor
    who has just logged out or has no account at all; the cookie is what those
    pages are served from.
    """
    if language:
        response.set_cookie(
            settings.LANGUAGE_COOKIE_NAME,
            language,
            max_age=settings.LANGUAGE_COOKIE_AGE,
            path=settings.LANGUAGE_COOKIE_PATH,
            domain=settings.LANGUAGE_COOKIE_DOMAIN,
            secure=settings.LANGUAGE_COOKIE_SECURE,
            httponly=settings.LANGUAGE_COOKIE_HTTPONLY,
            samesite=settings.LANGUAGE_COOKIE_SAMESITE,
        )
    else:
        response.delete_cookie(settings.LANGUAGE_COOKIE_NAME)
    return response


@require_POST
def set_language(request):
    """Switch the interface language, for members and signed-out visitors alike."""
    language = request.POST.get("language", "")
    if language and language not in dict(settings.LANGUAGES):
        return HttpResponseBadRequest("Unknown language")
    # Only ever come back to this site: `next` arrives from the form, and a
    # redirect that trusts it is an open redirect.
    target = request.POST.get("next") or request.META.get("HTTP_REFERER") or "/"
    if not url_has_allowed_host_and_scheme(
        target, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        target = "/"
    if request.user.is_authenticated:
        UserProfile.objects.filter(user=request.user).update(language=language)
    # The next page is rendered from the cookie, but anything already queued for
    # it — a flash message — is translated as it is written, so switch now.
    translation.activate(language or settings.LANGUAGE_CODE)
    return set_language_cookie(redirect(target), language)


@require_POST
@login_required
def set_feed_own_posts(request):
    """Put a member's own posts in the feed of the accounts they follow, or take them out."""
    profile = get_or_create_profile(request.user)
    wanted = request.POST.get("show_own") == "1"
    if profile.feed_shows_own_posts != wanted:
        profile.feed_shows_own_posts = wanted
        profile.save(update_fields=["feed_shows_own_posts"])
    # As above: `next` arrives from the form, and a redirect that trusts it is
    # an open redirect. The feed is where the switch is, so it is where a
    # request that names anywhere else lands.
    target = request.POST.get("next") or ""
    if not url_has_allowed_host_and_scheme(
        target, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        target = reverse("subscribed_timeline")
    return redirect(target)


FEDERATION_SWITCHES = (
    "fedi_enabled",
    "fedi_discoverable",
    "approves_followers",
    "fedi_watchlist",
    "fedi_watched",
    "fedi_rating_review",
)


@login_required
def settings_view(request):
    profile = get_or_create_profile(request.user)
    tab = request.POST.get("tab") or request.GET.get("tab", "account")
    if tab not in SETTINGS_TABS:
        tab = "account"
    profile_form = ProfileForm(instance=profile)

    if request.method == "POST":
        updated_fields = []
        if tab == "federation":
            # A switch that is off sends nothing at all, so what the form says is
            # what is here — not what is missing from it. Read the other way
            # round, as it was, a switch could be turned on and never off again.
            for field in FEDERATION_SWITCHES:
                value = field in request.POST
                if getattr(profile, field) != value:
                    setattr(profile, field, value)
                    updated_fields.append(field)
        elif tab == "privacy":
            privacy_form = DefaultVisibilityForm(request.POST, instance=profile)
            if not privacy_form.is_valid():
                messages.error(request, " ".join(privacy_form.errors["default_visibility"]))
                return redirect(f"{reverse('settings')}?tab=privacy")
            updated_fields.extend(privacy_form.changed_data)
        elif tab == "notifications":
            # Read the way the federation switches are read, and for the same
            # reason: a switch that is off sends nothing, so what the form says
            # is what is here rather than what is missing from it.
            from notifications.selectors import PUSH_SWITCH_FIELDS

            for field in PUSH_SWITCH_FIELDS:
                value = field in request.POST
                if getattr(profile, field) != value:
                    setattr(profile, field, value)
                    updated_fields.append(field)
        elif tab == "account":
            profile_form = ProfileForm(request.POST, instance=profile)
            if not profile_form.is_valid():
                # Back to the panel with the complaint next to the field that
                # caused it, rather than a redirect that throws away what was
                # typed and says only that something was wrong.
                return render(
                    request,
                    "users/settings.html",
                    {
                        "profile": profile,
                        "tab": tab,
                        "profile_form": profile_form,
                        **_account_panel(),
                    },
                )
            # Validating wrote the cleaned values onto ``profile``; what is
            # saved is settled below, once the rest of the panel has had its
            # say, so the whole form is one write.
            updated_fields.extend(profile_form.changed_data)
            if "gravatar_slug" in profile_form.changed_data and profile.gravatar_slug:
                if profile.update_avatar_from_gravatar():
                    # Written by the single save below, with the rest of the
                    # panel, so followers hear of the new picture and the new
                    # name in one Update rather than two.
                    updated_fields.append("avatar_url")
                    messages.success(request, _("Picture updated from Gravatar."))
                else:
                    messages.error(request, _("That Gravatar profile could not be read."))
            # A switch off sends nothing, so read from what the form carries.
            specials = "progress_includes_specials" in request.POST
            if profile.progress_includes_specials != specials:
                profile.progress_includes_specials = specials
                updated_fields.append("progress_includes_specials")
            if "hides_spoilers_shown" in request.POST:
                hides = "hides_spoilers" in request.POST
                if profile.hides_spoilers != hides:
                    profile.hides_spoilers = hides
                    updated_fields.append("hides_spoilers")
            # A select always submits, so an absent key is a form that does not
            # carry the field at all — not a member clearing their choice, which
            # arrives as the empty string.
            if "language" in request.POST:
                language = request.POST["language"]
                if (not language or language in dict(settings.LANGUAGES)) and (
                    profile.language != language
                ):
                    profile.language = language
                    updated_fields.append("language")
                    # The confirmation below is translated as it is written, one
                    # request before the new language would otherwise take effect.
                    translation.activate(language or settings.LANGUAGE_CODE)
            # Read the same way, and for the same reason. Kept out of
            # ProfileForm — a blank-allowed field on that form is optional, so
            # the partial account POSTs the suite makes would silently clear it
            # — and out of FEDERATED_FIELDS, because where somebody reads
            # release dates from is nobody else's business.
            if "country" in request.POST:
                country = request.POST["country"]
                if (not country or country in dict(COUNTRIES)) and profile.country != country:
                    profile.country = country
                    updated_fields.append("country")
                    # The set of countries this server fetches for has just
                    # changed, and it is cached for an hour.
                    forget_served_countries()
            if "appearance" in request.POST:
                appearance = request.POST["appearance"]
                if appearance in Appearance.values and profile.appearance != appearance:
                    profile.appearance = appearance
                    updated_fields.append("appearance")
        if updated_fields:
            profile.save(update_fields=updated_fields)
        if "approves_followers" in updated_fields and not profile.approves_followers:
            # Nobody is left asking at a door that is no longer shut.
            actor = getattr(request.user, "fediactor", None)
            let_in = accept_every_request(actor) if actor is not None else 0
            if let_in:
                messages.success(
                    request,
                    ngettext(
                        "%(count)d follow request accepted.",
                        "%(count)d follow requests accepted.",
                        let_in,
                    )
                    % {"count": let_in},
                )
        messages.success(request, _("Settings saved."))
        # Back to the panel the form was in: saving a federation switch used to
        # answer with the account panel, so there was no way to save and stay.
        response = redirect(f"{reverse('settings')}?tab={tab}")
        if tab == "account":
            set_language_cookie(response, profile.language)
        return response

    context = {"profile": profile, "tab": tab, "profile_form": profile_form}
    if tab == "account":
        context.update(_account_panel())
    if tab == "import":
        context.update(_import_panel(request.user))
    elif tab == "connections":
        context.update(_connections_panel(request.user))
    elif tab == "notifications":
        from notifications.selectors import push_panel

        context.update(push_panel(request.user))
    elif tab == "privacy":
        context["visibilities"] = Visibility.choices
    elif tab == "blocks":
        from fedi.views_blocks import panel

        context.update(panel(request.user))
    elif tab == "security":
        context.update(security_panel(request.user))
    return render(request, "users/settings.html", context)


def _account_panel() -> dict:
    """The choices the Account panel's menus offer.

    Drawn both for the panel and for a refused form sent back to it; the second
    used to go without them, and came back with the country menu empty.
    """
    return {
        "countries": [{"code": code, "name": name, "flag": flag(code)} for code, name in COUNTRIES],
        "appearances": Appearance.choices,
    }


def _import_panel(user) -> dict:
    """What the Import panel needs: the form, and any import already going.

    Read only when that panel is the one being drawn — every other panel would
    otherwise pay two queries for something it does not show.
    """
    from imports.forms import UploadForm
    from imports.selectors import jobs_of, unfinished_job

    return {
        "upload_form": UploadForm(),
        "import_job": unfinished_job(user),
        "past_jobs": jobs_of(user)[:5],
    }


def _connections_panel(user) -> dict:
    """What the Connections panel needs, which that app is the one to say.

    Read only when that panel is the one being drawn, for the same reason the
    import one is: the lists of events are queries that every other panel would
    otherwise pay for and then not show. What is in them is asked of
    :func:`connections.views.panel`, because the same context is drawn a second
    time from over there — a pull form that came back with a complaint on it is
    rendered rather than redirected, and two callers assembling the same page
    from two lists of keys is how one of them ends up missing something.
    """
    from connections.views import panel

    return panel(user)


@require_POST
def logout_view(request):
    """Sign out. A POST, because a link a prefetcher follows would do it too."""
    logout(request)
    return redirect("login")
