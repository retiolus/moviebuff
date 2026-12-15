from urllib.parse import urlparse

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import logout
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.db.models import Count
from django.db.models.functions import Coalesce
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
from fedi.audience import Visibility
from fedi.cards import build_card, local_author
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
from fedi.services.notes import take_down_post
from fedi.services.replies import withdraw_reply
from fedi.services.webfinger import ServerUnreachable, discover_actor
from fedi.spoilers import guard
from fedi.utils import may_deliver, normalize_ap_id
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
from moviebuff.calendar_choices import asked_choices, choice_rows, saved_choices, stored
from moviebuff.calendar_freshness import queue_warm
from moviebuff.countries import (
    COUNTRIES,
    forget_served_countries,
    reference_country,
)
from moviebuff.facts import flag
from moviebuff.iso_names import country_name
from moviebuff.pagination import page_of, paged_render
from moviebuff.sensitive import Category, Treatment
from moviebuff.sensitive_titles import (
    TITLE_PATHS,
    server_treatments,
    shown_to,
    treatments_for,
    warn_posts,
    warned,
    without_hidden,
)
from moviebuff.shelves import (
    ACTIVITY,
    POSTERS_PER_PAGE,
    WATCHED,
    WATCHING,
    WATCHLIST,
    badge_for_reader,
    read_shelf,
    shelf_view,
    watched_cards,
    watching_cards,
    watchlist_cards,
)
from moviebuff.throttle import log_in_first, may_reach_out
from moviebuff.time_zones import is_offered, regions
from moviebuff.visibility import narrowed, visible_to
from moviebuff.watchlist_comparison import compared
from moviebuff.year_page import year_page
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
from .views_calendar import feed_addresses
from .views_two_factor import security_panel

ACCOUNTS_SHOWN = 30


def search_profiles(request, query=None):
    if query is None:
        query = (request.GET.get("q") or "").strip()
    if not query.startswith("@"):
        return redirect("search")

    username, _, host = query[1:].strip().partition("@")
    host = host.lower()
    results = accounts_named(username, host=host, limit=ACCOUNTS_SHOWN)

    # A full handle names one account: ask its server even when others there share part of the name.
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

    An account found is kept, unless it is out of reach on this server.
    """
    try:
        actor_id, _, display_name, avatar_url = discover_actor(username, host)
    except ServerUnreachable:
        # The server may be there but silent: never report "nobody found" for it.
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

    Callers that cannot spell out a username (launcher shortcut, sign-in landing) use this address.
    """
    return redirect("actor", username=request.user.username)


PROFILE_TABS = ("activity", "watching", "watched", "watchlist", "lists", "calendar", "year")

# Tabs only the page's owner may read (a year counts private entries), enforced here: the remote
# profile does not clamp ?tab=. Lists are not among them: each says who may read it.
OWNER_TABS = ("calendar", "year")

_SHELF_READERS = {
    WATCHING: watching_cards,
    WATCHED: watched_cards,
    WATCHLIST: watchlist_cards,
}
SHELF_TABS = tuple(_SHELF_READERS)


def _profile_posts(actor, *, visible):
    """Return every stored version of the notes ``actor`` posted that ``visible`` lets be read."""
    qs = actor.activities.filter(
        type__in=["Create", "Update"],
        payload__object__type="Note",
        # An answer belongs under what it answers, not on a page of films.
        answers="",
        deleted_at__isnull=True,
    )
    return narrowed(qs, visible)


def _profile_activities(actor, *, visible, viewer):
    """Return the newest row of each note ``actor`` has posted that ``viewer`` is allowed to see.

    ``visible`` is :func:`moviebuff.visibility.visible_to` for that reader.
    """
    if not actor:
        return FediActivity.objects.none()
    rows = newest_per_note(_profile_posts(actor, visible=visible))
    return without_hidden(rows, viewer, TITLE_PATHS, owner="actor__user")


def _profile_post_count(actor, *, visible, viewer) -> int:
    """Count the notes :func:`_profile_activities` returns without picking each one's newest row."""
    if not actor:
        return 0
    rows = without_hidden(
        _profile_posts(actor, visible=visible), viewer, TITLE_PATHS, owner="actor__user"
    )
    return rows.exclude(object_id="").values("object_id").distinct().count()


def _profile_counts(user, actor, *, viewer, visible, known=None) -> dict:
    """Return how much there is to read under each tab of ``user``'s page.

    ``known`` carries what the open tab already worked out, so it is not asked twice.
    """
    known = known or {}
    counts = {}
    if "activity" in known:
        counts["activity"] = known["activity"]
    else:
        counts["activity"] = _profile_post_count(actor, visible=visible, viewer=viewer)

    def films(rows):
        return without_hidden(rows, viewer, owner="user").count()

    def series(pairs):
        return sum(1 for show, _when in pairs if shown_to(viewer, show, owner=user))

    for key, query in (
        # Watched and watchlist count films and shows together; watching holds only series.
        ("watching", lambda: series(watching_shows(user, visible))),
        (
            "watched",
            lambda: films(watched_movies(user, visible)) + series(watched_shows(user, visible)),
        ),
        (
            "watchlist",
            lambda: (
                films(narrowed(Watchlist.objects.live(), visible).filter(user=user))
                + series(watchlist_shows(user, visible))
            ),
        ),
        ("lists", lambda: _lists_count(user, viewer)),
    ):
        counts[key] = known[key] if key in known else query()
    return counts


def _lists_count(user, viewer) -> int:
    count = lists_on_profile(user, viewer).count()
    if viewer == user:
        count += lists_shared_with(user).count()
    return count


def _note_movie_id(obj: dict) -> int | None:
    """The local movie a profile note is about: the one its text links to, else its own address."""
    return local_movie_id_in(obj.get("content")) or local_movie_id(obj.get("url"))


def _activity_page(request, actor, *, visible, shelf: str = ""):
    """Return one page of what an account posted, as the cards that draw it.

    ``shelf`` narrows it to the entries that put something on one shelf (the shelf's Activity view).
    """
    qs = _profile_activities(actor, visible=visible, viewer=request.user)
    if shelf:
        qs = qs.filter(action=shelf)
    # A record of the past stands where it happened; the pk keeps pages from overlapping.
    qs = qs.annotate(at=Coalesce("stands_at", "created_at")).order_by("-at", "-pk")
    page_obj, next_page_url = page_of(
        request, qs.values("payload", "created_at", "visibility"), TIMELINE_PAGE_SIZE
    )

    notes = [
        (act, obj, _note_movie_id(obj))
        for act in page_obj.object_list
        for obj in [act["payload"].get("object", {})]
    ]
    movie_ids = {mid for _, _, mid in notes if mid}
    note_ids = [obj["id"] for _, obj, _ in notes if obj.get("id")]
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
    lists = list_previews((("", obj) for _, obj, _ in notes), reaches_out=False)
    activities = []
    for act, obj, mid in notes:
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
    warn_posts(activities, request.user)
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
    # What of this member's entries the reader may see: none while a block stands, whoever made it.
    visible = () if controls["apart"] else visible_to(request.user, user)

    activities = []
    page_obj = None
    next_page_url = ""
    shelf = None
    comparison = None
    calendar = None
    year = None
    shared_lists = []
    starter_tiles = None
    fragment = "users/components/poster_card_list.html"
    # What drawing this tab worked out, so the strip of tabs does not ask again.
    known_counts = {}

    # Who may read each list or card the page draws; Unlisted keeps them out of search engines.
    drawn = ()

    if tab in SHELF_TABS and (view := shelf_view(request, tab))["view"] == ACTIVITY:
        shelf = view
        fragment = "moviebuff/partials/activity_feed.html"
        page_obj, next_page_url, activities = _activity_page(
            request, actor, visible=visible, shelf=tab
        )
        drawn = (act["visibility"] for act in page_obj.object_list)
    elif tab in SHELF_TABS:
        held = warned(_SHELF_READERS[tab](user, visible), request.user, owner=user)
        # The tab counts the whole shelf, never the part being read.
        known_counts[tab] = len(held)
        if tab == WATCHLIST and not is_owner:
            held, comparison = compared(request, held)
        cards, shelf = read_shelf(request, tab, held)
        page_obj, next_page_url = page_of(request, cards, POSTERS_PER_PAGE)
        if not is_owner:
            badge_for_reader(request.user, page_obj.object_list)
        if is_owner and not shelf["holds"]:
            starter_tiles = _starter_tiles(user)
    elif tab == "calendar":
        fragment, page_obj, next_page_url, calendar = _calendar_page(request, user)
    elif tab == "year":
        fragment = "users/components/year.html"
        year = year_page(user, request, timezone.localdate())
    elif tab == "lists":
        fragment = "lists/components/list_rows.html"
        page_obj, next_page_url = page_of(
            request, lists_on_profile(user, request.user), POSTERS_PER_PAGE
        )
        # Lists shared with this member: read on the first screenful only.
        if is_owner and not page_obj.has_previous():
            shared_lists = list(lists_shared_with(user))
        known_counts["lists"] = page_obj.paginator.count + len(shared_lists)
        drawn = (lst.visibility for lst in page_obj.object_list)
    else:
        fragment = "moviebuff/partials/activity_feed.html"
        page_obj, next_page_url, activities = _activity_page(request, actor, visible=visible)
        # The paginator has counted the rows it slices: that is the number above the tab.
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
            "comparison": comparison,
            "calendar": calendar,
            "year": year,
            "shared_lists": shared_lists,
            "starter_tiles": starter_tiles,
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
            **_remote_follow(request, user),
            "follow_counts": follow_counts(actor, include_pending=is_owner),
        },
    )
    if any(visibility != Visibility.PUBLIC for visibility in drawn):
        response["X-Robots-Tag"] = "noindex"
    return response


def _remote_follow(request, user) -> dict:
    """What a visitor's Follow needs: where it sends them, and how to sign in here instead."""
    if request.user.is_authenticated or not settings.ACTIVITYPUB_ENABLED:
        return {}
    if not get_or_create_profile(user).fedi_enabled:
        return {}
    return {
        "remote_follow": reverse("remote_follow", args=[user.username]),
        "log_in": log_in_first(request.get_full_path()),
    }


def _starter_tiles(user):
    """The services to start from on an empty shelf, ``None`` once the library holds anything."""
    from moviebuff.welcome import library_is_empty, tiles

    return tiles(user) if library_is_empty(user) else None


def _calendar_page(request, user):
    profile = get_or_create_profile(user)
    how = reading(request, timezone.localdate(), saved_choices(profile))
    how["country"] = reference_country(profile, getattr(request, "LANGUAGE_CODE", ""))
    how["flag"] = flag(how["country"])
    how["country_name"] = country_name(how["country"])
    # Says somebody is looking, at most twice an hour; the TMDB fetch is the warmer's job.
    queue_warm(user)
    found = entries(user, how=how, country=how["country"])
    how["holds"] = len(found)
    if how["shows_month"]:
        # No paging: a month is reached through the links above it.
        how["grid"] = month_grid(found, how)
        how["holds_month"] = how["grid"]["holds"]
    if not how["shows_agenda"]:
        return "users/components/calendar_month.html", None, "", how
    # Held to the agenda's window: the grid's weeks may reach further back than an agenda opens.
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

    # An answer is tombstoned in its thread and its Delete sent to whoever it named.
    answer = FediReply.objects.filter(
        ap_id=normalize_ap_id(note_id), author_actor_id=actor.actor_id
    ).first()
    if answer is not None:
        withdraw_reply(actor, answer)
        messages.success(request, _("Post deleted."))
        return HttpResponseRedirect(request.META.get("HTTP_REFERER", "/"))

    published = may_deliver(request.user)
    outcome = take_down_post(actor, note_id, publish=published)
    if outcome == "list":
        messages.error(request, _("This post is a list's: delete the list to take it down."))
    elif outcome == "none":
        messages.info(request, _("This post is no longer here."))
    else:
        messages.success(request, _("Post deleted."))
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
    """Carry a language choice in the cookie, so it survives signing out."""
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
    language = request.POST.get("language", "")
    if language and language not in dict(settings.LANGUAGES):
        return HttpResponseBadRequest("Unknown language")
    # `next` arrives from the form: trusting it is an open redirect.
    target = request.POST.get("next") or request.META.get("HTTP_REFERER") or "/"
    if not url_has_allowed_host_and_scheme(
        target, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        target = "/"
    if request.user.is_authenticated:
        UserProfile.objects.filter(user=request.user).update(language=language)
    # Queued flash messages are translated as written, so switch now.
    translation.activate(language or settings.LANGUAGE_CODE)
    return set_language_cookie(redirect(target), language)


# What each of the subscribed feed's buttons posts, and the profile field it turns.
FEED_SWITCHES = {
    "show_own": "feed_shows_own_posts",
    "show_other_topics": "feed_shows_other_topics",
}


@require_POST
@login_required
def set_feed_own_posts(request):
    """Apply a choice of the subscribed feed's menu: the field the pressed button names."""
    profile = get_or_create_profile(request.user)
    changed = []
    for name, field in FEED_SWITCHES.items():
        wanted = request.POST.get(name)
        if wanted is not None and getattr(profile, field) != (wanted == "1"):
            setattr(profile, field, wanted == "1")
            changed.append(field)
    if changed:
        profile.save(update_fields=changed)
    # `next` arrives from the form: trusting it is an open redirect.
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
            # An off switch sends nothing: read what the form says, not what is missing.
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
            # Same reading as the federation switches: an off switch is absent from the form.
            from notifications.alerts import CHOICE_FIELDS as ALERT_CHOICE_FIELDS
            from notifications.alerts import SWITCH_FIELDS as ALERT_SWITCH_FIELDS
            from notifications.selectors import PUSH_SWITCH_FIELDS

            # Only where the panel drew the switch: a role without it today keeps it for tomorrow.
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
                # Back to the panel with the error next to its field, keeping what was typed.
                return render(
                    request,
                    "users/settings.html",
                    {
                        "profile": profile,
                        "tab": tab,
                        "profile_form": profile_form,
                        **_account_panel(profile),
                    },
                )
            # Validating wrote the cleaned values onto ``profile``; the save below settles them.
            updated_fields.extend(profile_form.changed_data)
            if "gravatar_slug" in profile_form.changed_data and profile.gravatar_slug:
                if profile.update_avatar_from_gravatar():
                    # Written by the single save below, so followers get one Update, not two.
                    updated_fields.append("avatar_url")
                    messages.success(request, _("Picture updated from Gravatar."))
                else:
                    messages.error(request, _("That Gravatar profile could not be read."))
            # A switch off sends nothing, so read from what the form carries.
            specials = "progress_includes_specials" in request.POST
            if profile.progress_includes_specials != specials:
                profile.progress_includes_specials = specials
                updated_fields.append("progress_includes_specials")
            for field in ("watching_clears_watchlist", "hides_spoilers", "swipes_tabs"):
                if f"{field}_shown" in request.POST:
                    on = field in request.POST
                    if getattr(profile, field) != on:
                        setattr(profile, field, on)
                        updated_fields.append(field)
            chosen = _sensitive_titles_chosen(request.POST, profile.sensitive_titles)
            if chosen != profile.sensitive_titles:
                profile.sensitive_titles = chosen
                updated_fields.append("sensitive_titles")
            # A select always submits: absent means no field in the form, "" a cleared choice.
            if "language" in request.POST:
                language = request.POST["language"]
                if (not language or language in dict(settings.LANGUAGES)) and (
                    profile.language != language
                ):
                    profile.language = language
                    updated_fields.append("language")
                    # The confirmation is translated as written, before the new language applies.
                    translation.activate(language or settings.LANGUAGE_CODE)
            # Kept out of ProfileForm (blank-allowed fields there are optional, so partial POSTs
            # would clear it) and out of FEDERATED_FIELDS (nobody else's business).
            if "country" in request.POST:
                country = request.POST["country"]
                if (not country or country in dict(COUNTRIES)) and profile.country != country:
                    profile.country = country
                    updated_fields.append("country")
                    # The set of countries fetched for changed; it is cached for an hour.
                    forget_served_countries()
            if "time_zone" in request.POST:
                zone = request.POST["time_zone"]
                if (not zone or is_offered(zone)) and profile.time_zone != zone:
                    profile.time_zone = zone
                    updated_fields.append("time_zone")
            if "appearance" in request.POST:
                appearance = request.POST["appearance"]
                if appearance in Appearance.values and profile.appearance != appearance:
                    profile.appearance = appearance
                    updated_fields.append("appearance")
            if "calendar_choices_shown" in request.POST:
                calendar_chosen = asked_choices(request.POST)
                if calendar_chosen != saved_choices(profile):
                    profile.calendar_choices = stored(*calendar_chosen)
                    updated_fields.append("calendar_choices")
        if updated_fields:
            profile.save(update_fields=updated_fields)
        if "approves_followers" in updated_fields and not profile.approves_followers:
            # Nobody is left asking at a door that is not shut.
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
        # Back to the panel the form was in, so a federation switch can be saved and stay.
        response = redirect(f"{reverse('settings')}?tab={tab}")
        if tab == "account":
            set_language_cookie(response, profile.language)
        return response

    context = {"profile": profile, "tab": tab, "profile_form": profile_form}
    if tab == "account":
        context.update(_account_panel(profile))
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


def _account_panel(profile) -> dict:
    chosen = profile.time_zone
    return {
        "countries": [{"code": code, "name": name, "flag": flag(code)} for code, name in COUNTRIES],
        "appearances": Appearance.choices,
        "time_zone_regions": regions(),
        # A zone the list does not offer stays selected, or the next save would clear it.
        "time_zone_unlisted": chosen if chosen and not is_offered(chosen) else "",
        "sensitive_choices": _sensitive_choices(profile),
        "treatments": Treatment.choices,
        "calendar_feed": feed_addresses(profile),
        "calendar_choices": choice_rows(*saved_choices(profile)),
    }


def _sensitive_choices(profile) -> list[dict]:
    """The kinds the server does not hide, each with how the member meets it."""
    server = server_treatments()
    own = treatments_for(profile.user)
    return [
        {"kind": kind, "label": kind.label, "chosen": own[kind]}
        for kind in Category
        if server[kind] != Treatment.HIDDEN
    ]


def _sensitive_titles_chosen(posted, kept: dict) -> dict:
    """The member's treatments after the form, each kept only where it is not the server's."""
    server = server_treatments()
    chosen = dict(kept)
    for kind, treatment in server.items():
        picked = posted.get(f"sensitive_{kind}")
        if treatment == Treatment.HIDDEN or picked not in Treatment.values:
            continue
        if picked == treatment:
            chosen.pop(kind, None)
        else:
            chosen[kind] = picked
    return chosen


PAST_IMPORTS_SHOWN = 10


def _import_panel(user) -> dict:
    from imports.selectors import tiles, unfinished_job

    return {
        "tiles": tiles(user),
        "import_job": unfinished_job(user),
        "past_jobs": user.import_jobs.all()[:PAST_IMPORTS_SHOWN],
    }


def _connections_panel(user) -> dict:
    from connections.rows import tiles

    return {"tiles": tiles(user)}


@require_POST
def logout_view(request):
    """Sign out. A POST, because a link a prefetcher follows would do it too."""
    logout(request)
    return redirect("login")
