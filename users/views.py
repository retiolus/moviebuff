from urllib.parse import urlparse
from uuid import uuid4

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import logout
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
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
    FediRemoteActor,
    FediReply,
)
from fedi.selectors import (
    account_controls,
    approvals_of,
    follow_counts,
    follow_offer,
    follow_panel,
    newest_per_note,
    reactions_for,
    relations_of,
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
from fedi.views import TIMELINE_PAGE_SIZE, acting_actor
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
from moviebuff.throttle import log_in_first, may_reach_out
from moviebuff.visibility import narrowed, visible_to
from movies.models import Movie, Watchlist
from movies.selectors import watched_movies
from tv.selectors import watched_shows, watching_shows, watchlist_shows

from .forms import DefaultVisibilityForm, ProfileForm
from .models import (
    HIDDEN_RESTRICTIONS,
    Appearance,
    NotificationSound,
    UserProfile,
    get_or_create_profile,
)
from .selectors import accounts_named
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
    return render(request, "users/home.html", {"dev_server_notice": settings.DEV_SERVER_NOTICE})


# How many accounts the @ search lists. An exact handle comes first, so a
# longer list would only hold more people whose names merely contain the words.
ACCOUNTS_SHOWN = 30


def search_profiles(request, query=None):
    """Find accounts, here and on other servers, by handle or name.

    Reached only through :func:`moviebuff.search.search`, which decides that a
    query beginning with @ is about people rather than the catalogue and hands
    the words it decided on over with it. The same accounts as the few named
    above a title search (:func:`users.selectors.accounts_named`), listed
    whole.
    """
    if query is None:
        query = (request.GET.get("q") or "").strip()
    if not query.startswith("@"):
        return redirect("search")

    username, _, host = query[1:].strip().partition("@")
    host = host.lower()
    results = accounts_named(username, host=host, limit=ACCOUNTS_SHOWN)

    # A full handle names one account, which its server can be asked about when
    # this one has not met it — even when others there share part of its name.
    unreachable = ""
    wanted = f"@{username}@{host}".lower()
    here = (urlparse(settings.ACTIVITYPUB_DOMAIN).hostname or "").lower()
    known = any(found["handle"].lower() == wanted for found in results)
    if username and host and host != here and not known:
        if not may_reach_out(request):
            return redirect(log_in_first(request.get_full_path()))
        discovered, unreachable = _discovered(username, host)
        if discovered:
            others = [found for found in results if found["url"] != discovered["url"]]
            results = [discovered, *others]

    _offer_to_follow(request, results)
    return render(
        request,
        "users/profile_search_results.html",
        {"results": results, "query": query, "unreachable": unreachable},
    )


def _offer_to_follow(request, accounts) -> None:
    """Put a follow button on each account found, reading the reader's follows once for all."""
    if not request.user.is_authenticated:
        return
    ids = [found["actor_id"] for found in accounts if found["actor_id"]]
    relations = relations_of(request.user, ids)
    approvals = approvals_of(ids)
    here = request.get_full_path()
    for found in accounts:
        found["follow"] = follow_offer(
            request.user,
            found["actor_id"],
            found["handle"],
            next_url=here,
            relation=relations.get(found["actor_id"]),
            approves=approvals.get(found["actor_id"], False),
        )


def _discovered(username, host) -> tuple[dict | None, str]:
    """Ask ``host`` for ``username`` by WebFinger: the account found, or the server that was silent.

    An account found is kept, so that the next search finds it here, unless it
    is out of reach on this server, in which case it is neither kept nor
    offered.
    """
    try:
        actor_id, _, display_name, avatar_url = discover_actor(username, host)
    except ServerUnreachable:
        # The account may well be there; the server that would say so is not
        # answering. Reporting that nobody was found would be this server
        # putting words in another one's mouth.
        return None, host
    except Http404:
        return None, ""
    if not actor_id or is_suspended(actor_id):
        return None, ""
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
    return {
        "actor_id": actor_id,
        "name": display_name or username,
        "handle": f"@{username}@{discovered_host}",
        "url": remote_profile_url(discovered_host, username),
        "avatar_url": peer_link(avatar_url),
        "is_local": False,
    }, ""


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
    lists = list_previews(
        (("", act["payload"].get("object", {})) for act in page_obj.object_list),
        reaches_out=False,
    )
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
    if not is_owner and get_or_create_profile(user).restriction in HIDDEN_RESTRICTIONS:
        raise Http404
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

    if tab in SHELF_TABS and (view := shelf_view(request, tab))["view"] == ACTIVITY:
        shelf = view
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
            from notifications.alerts import CHOICE_FIELDS as ALERT_CHOICE_FIELDS
            from notifications.alerts import SWITCH_FIELDS as ALERT_SWITCH_FIELDS
            from notifications.selectors import PUSH_SWITCH_FIELDS

            # An alert's switch only where the panel drew it: a role without
            # that alert today must not lose the switch it would have tomorrow.
            shown = set(request.POST.getlist("alerts_shown")).intersection(ALERT_SWITCH_FIELDS)
            for field in (*PUSH_SWITCH_FIELDS, "plays_sound", *sorted(shown)):
                if field in ALERT_CHOICE_FIELDS:
                    value = request.POST.get(field)
                    if value not in dict(UserProfile._meta.get_field(field).flatchoices):
                        continue
                else:
                    value = field in request.POST
                if getattr(profile, field) != value:
                    setattr(profile, field, value)
                    updated_fields.append(field)
            sound = request.POST.get("notification_sound")
            if sound in NotificationSound.values and profile.notification_sound != sound:
                profile.notification_sound = sound
                updated_fields.append("notification_sound")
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


# How many past imports the Import tab lists, all services together.
PAST_IMPORTS_SHOWN = 10


def _import_panel(user) -> dict:
    """What the Import tab needs: the services to pick from, and the imports run.

    Read only when that tab is the one being drawn — every other tab would
    otherwise pay for something it does not show.
    """
    from imports.selectors import tiles, unfinished_job

    return {
        "tiles": tiles(user),
        "import_job": unfinished_job(user),
        "past_jobs": user.import_jobs.all()[:PAST_IMPORTS_SHOWN],
    }


def _connections_panel(user) -> dict:
    """What the Connections tab needs: one tile per kind of server, with its state."""
    from connections.rows import tiles

    return {"tiles": tiles(user)}


@require_POST
def logout_view(request):
    """Sign out. A POST, because a link a prefetcher follows would do it too."""
    logout(request)
    return redirect("login")
