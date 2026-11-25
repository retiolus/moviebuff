import json
import mimetypes
import re
from collections.abc import Callable
from datetime import timedelta
from functools import wraps
from math import ceil
from typing import Any, NamedTuple
from urllib.parse import urlparse
from xml.sax.saxutils import quoteattr

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.db.models import Count, F
from django.db.models.functions import Coalesce
from django.http import (
    Http404,
    HttpRequest,
    HttpResponse,
    HttpResponsePermanentRedirect,
    JsonResponse,
    StreamingHttpResponse,
)
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import resolve, reverse
from django.utils import timezone
from django.utils.cache import patch_cache_control, patch_vary_headers
from django.utils.encoding import iri_to_uri
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.safestring import mark_safe
from django.utils.text import slugify
from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from fedi.actors.services import accept_follower, create_following, delete_following, turn_away
from fedi.audience import (
    OPEN_VISIBILITIES,
    PUBLIC_AUDIENCE,
    Visibility,
    addressed,
    reach_of,
)
from fedi.selectors import (
    FOLLOW_LIST_PAGE_SIZE,
    FOLLOWERS,
    FOLLOWING,
    REQUESTS,
    THREAD_PAGE_SIZE,
    account_controls,
    answer_rows,
    audiences_readable_by,
    flatten_thread,
    follow_counts,
    follow_offer,
    follow_panel,
    follow_rows,
    may_read_post,
    members_named,
    newest_per_note,
    post_pages,
    posts_held,
    reactions_for,
    readable_posts,
    relations_of,
    replies_under,
    shared_rows,
    standing_post,
    strip_replies,
    under_a_post_about_a_title,
)
from fedi.services.accounts import without_removed
from fedi.services.addressing import recipients
from fedi.services.blocks import reads_nothing_of, unseen_by
from fedi.services.domains import is_suspended
from fedi.services.notes import as_first_sight
from fedi.services.webfinger import discover_actor
from fedi.sse import event_stream
from fedi.swr import schedule_list_checks, schedule_revalidation
from moviebuff.logs import log_evt
from moviebuff.pagination import (
    merge_newest_first,
    page_of,
    page_window,
    paged_render,
)
from moviebuff.shelves import (
    POSTERS,
    POSTERS_PER_PAGE,
    read_shelf,
    shelf_view,
)
from moviebuff.throttle import client_address, log_in_first, may_reach_out, within_budget
from moviebuff.version import REPOSITORY, running_version
from moviebuff.visibility import (
    FOR_A_FOLLOWER,
    follows_from_afar,
    may_read_ours,
    readable,
)
from movies.models import Movie
from users.models import HIDDEN_RESTRICTIONS, RegistrationMode, get_or_create_profile
from users.selectors_sign_ups import registration_mode

from .actors.document import actor_document, instance_actor_document
from .answers import answered_id, answering
from .cards import (
    WATCHED,
    WATCHING,
    WATCHLIST,
    build_card,
    local_author,
    note_addresses,
    remote_author,
)
from .forms import FollowAnswerForm, FollowerForm, ReplyDeleteForm, ReplyForm
from .hashtags import hashtag_key
from .list_cards import (
    how_far_read,
    list_previews,
    peer_lists,
    preview_works,
    readable_peer_lists,
)
from .models import (
    FediActivity,
    FediFollower,
    FediFollowing,
    FediInboxActivity,
    FediInstanceActor,
    FediReaction,
    FediRemoteActivity,
    FediRemoteActor,
    FediRemoteState,
    FediReply,
    is_suspended_member,
)
from .services.hashtags import hidden_hashtags
from .services.movies import ensure_movie_from_note
from .services.note_collections import likes_of, public_answers_of, public_shares_of, served
from .services.notes import note_document
from .services.reactions import NotOpenToAll, known_post, put_reaction, take_reaction
from .services.readers import read_again
from .services.remote_sync import actor_defaults, sync_is_due
from .services.replies import AnswerTooWide, local_note_activity, post_reply, withdraw_reply
from .services.standings import shelf_items
from .services.threads import ask_for_thread, thread_walking
from .services.tv import WIRE_TO_SHELF_STATE
from .serving import (
    as2,
    open_to_browsers,
    page_number,
    reader_for,
    refused,
    shaped_by_signer,
    shared,
    signed_reads_budgeted,
    signer_for,
)
from .shelves import peer_shelves
from .spoilers import folded_marks, guard
from .tasks import (
    _queue,
    process_inbox_activity,
    sync_remote_actor_task,
)
from .utils import (
    absolute_url,
    address_in,
    costing_only_the_note,
    is_activitypub_media_type,
    normalize_ap_id,
    parse_signature_header,
    read_each_note,
    sanitize_remote_html,
    wants_activitypub,
)
from .utils_actor import actor_of, canonicalize_local_actor
from .utils_remote import (
    is_local_iri,
    local_movie_id,
    local_movie_id_in,
    peer_link,
)

PAGE_SIZE = 10
TIMELINE_PAGE_SIZE = 20

# Said where a boost of a post not written for everyone is refused: a boost publishes it to
# everyone.
NOT_PUBLIC_BOOST = gettext_lazy("This post isn't public: it can't be boosted.")
ANSWER_TOO_WIDE = gettext_lazy("An answer can't reach more people than the post it answers.")


def _movie_id_from_links(obj: dict) -> int | None:
    """Return the movie a note links to, when this server is the one serving it."""
    return local_movie_id_in(obj.get("content")) or local_movie_id(obj.get("url"))


def _sanitize_html(html: str) -> str:
    return sanitize_remote_html(html)


def _local_stream(viewer, *, widely=False, **narrowing):
    """This server's own posts, newest first, shaped for a feed to merge.

    Nothing by an account kept from ``viewer`` (:func:`unseen_by`).
    """
    posts = FediActivity.objects.filter(
        type__in=["Create", "Update"],
        payload__object__type="Note",
        deleted_at__isnull=True,
        # A feed says what is happening: an imported decade of viewings was not watched this
        # afternoon.
        backfilled=False,
        **narrowing,
    )
    return (
        newest_per_note(unseen_by(posts, viewer, "actor__actor_id", widely=widely))
        .order_by("-created_at")
        .values(
            "id",
            "payload",
            "visibility",
            "actor__user__username",
            "actor__user__userprofile__avatar_url",
            "actor__user__userprofile__display_name",
            "actor__actor_id",
            at=F("created_at"),
        )
    )


def _remote_stream(viewer, *, authors=None, reader=None, widely=False, **narrowing):
    """What other servers have sent us, in the same shape and the same order.

    ``narrowing`` applies to the post that stands for each note, after edits settle.
    """
    posts = unseen_by(
        without_removed(
            FediRemoteActivity.objects.filter(
                type__in=["Create", "Update"], payload__object__type="Note"
            )
        ),
        viewer,
        "remote_actor__id",
        widely=widely,
    )
    if authors is not None:
        posts = posts.filter(remote_actor_id__in=authors)
    standing = newest_per_note(posts).filter(**narrowing)
    if reader is not None:
        standing = readable_posts(standing, reader)
    return (
        standing.annotate(at=Coalesce("published_at", "created_at"))
        .order_by("-at")
        .values(
            "id",
            "payload",
            "at",
            "audience",
            "listed",
            "remote_actor__username",
            "remote_actor__display_name",
            "remote_actor__avatar_url",
            "remote_actor__id",
        )
    )


class _PageOfNotes(NamedTuple):
    """What a page of cards reads off its notes, for all of them at once."""

    movies: dict
    note_movies: dict[str, int]
    reply_counts: dict[str, int]
    threads: dict
    reactions: dict
    answered: dict
    lists: dict

    def card_fields(self, sender: str, note_id: str) -> dict:
        """Return what one note's card takes from the page."""
        mid = self.note_movies.get(note_id)
        return {
            "movie": self.movies.get(mid) if mid else None,
            "replies": self.reply_counts.get(note_id, 0),
            "thread": self.threads.get(note_id),
            "reactions": self.reactions.get(note_id),
            "answering": self.answered.get(note_id),
            "list_preview": self.lists.get((sender, note_id)),
        }


def _film_id_of(obj: dict) -> int | None:
    with costing_only_the_note(obj):
        movie = ensure_movie_from_note(obj)
        return movie.id if movie else _movie_id_from_links(obj)
    return None


def _read_page_of_notes(
    request, posts: list[tuple[str, dict]], *, threads: bool = True
) -> _PageOfNotes:
    """Read what the ``(sender, note)`` pairs of a page need, each note costing only itself."""
    note_ids = []
    note_movies: dict[str, int] = {}
    for _sender_id, obj in posts:
        # Keyed as the tables are (``note_id_of`` in fedi/models.py): as the peer spelled it,
        # nothing counted under a NeoDB post would find its card.
        note_id = address_in(obj.get("id"))
        mid = _film_id_of(obj)
        if mid:
            note_movies[note_id] = mid
        if note_id:
            note_ids.append(note_id)
    reader = actor_of(request.user)
    viewer = acting_actor(request)
    return _PageOfNotes(
        movies=Movie.objects.in_bulk(note_movies.values()),
        note_movies=note_movies,
        reply_counts={
            r["parent_note_id"]: r["c"]
            for r in FediReply.objects.readable_by(reader)
            .filter(parent_note_id__in=note_ids, deleted_at__isnull=True)
            .values("parent_note_id")
            .annotate(c=Count("id"))
        },
        threads=read_each_note(lambda ids: replies_under(ids, viewer, reader=reader), note_ids)
        if threads
        else {},
        reactions=read_each_note(lambda ids: reactions_for(ids, viewer), note_ids),
        answered=read_each_note(
            lambda notes: answering(notes, reader=request.user), [obj for _, obj in posts]
        ),
        lists=read_each_note(
            lambda notes: list_previews(notes, reaches_out=may_reach_out(request)), posts
        ),
    )


def _who_wrote(act: dict) -> tuple[dict, dict | None]:
    """Return the byline of a feed row, and who passed it on."""
    if "actor__user__username" in act:
        return (
            local_author(
                act["actor__user__username"],
                display_name=act.get("actor__user__userprofile__display_name") or "",
                avatar=act.get("actor__user__userprofile__avatar_url") or "",
            ),
            None,
        )
    author = remote_author(
        act.get("remote_actor__id"),
        act.get("remote_actor__username"),
        display_name=act.get("remote_actor__display_name") or "",
        avatar=act.get("remote_actor__avatar_url") or "",
    )
    if not act.get("shared_by__id"):
        return author, None
    return author, remote_author(
        act["shared_by__id"],
        act["shared_by__username"],
        display_name=act.get("shared_by__display_name") or "",
        avatar=act.get("shared_by__avatar_url") or "",
    )


def _feed_cards(request, rows) -> list:
    """Draw one screenful of a feed, whichever table each row came from."""
    posts = [(_sender(act), act["payload"].get("object", {})) for act in rows]
    page = _read_page_of_notes(request, posts)
    activities = []
    for act, (sender, obj) in zip(rows, posts, strict=True):
        # A post of ours is at home under its own id; a peer's is drawn on a page here.
        ours = "actor__user__username" in act
        author, shared_by = {}, None
        with costing_only_the_note(obj):
            author, shared_by = _who_wrote(act)
        card = build_card(
            obj,
            **page.card_fields(sender, address_in(obj.get("id"))),
            created=act["at"],
            visibility=act["visibility"]
            if ours
            else reach_of(act["audience"], listed=act["listed"]),
            author=author,
            local_url="" if ours else reverse("remote_note", args=[act["id"]]),
            shared_by=shared_by,
        )
        # The reader's own post: not taken down from the feed, and nobody reports their own.
        card["mine"] = act.get("actor__user__username") == request.user.get_username()
        activities.append(card)
    guard(activities, request.user)
    return activities


def _sender(act: dict) -> str:
    """Return the peer a feed row came from, or ``""`` for one of ours."""
    return "" if "actor__user__username" in act else act["remote_actor__id"]


def _feed_response(request, streams, scope, **extra):
    """Answer with the screenful of the merged feed that was asked for."""
    combined = merge_newest_first(streams, request, TIMELINE_PAGE_SIZE, key="at")
    for act in combined:
        act.setdefault("visibility", "public")
    page_obj, next_page_url = page_of(request, combined, TIMELINE_PAGE_SIZE)
    context = {
        "activities": _feed_cards(request, page_obj.object_list),
        "page_obj": page_obj,
        "next_page_url": next_page_url,
        "scope": scope,
        **extra,
    }
    response = paged_render(
        request,
        "fedi/feed.html",
        "moviebuff/partials/activity_feed.html",
        context,
    )
    patch_vary_headers(response, ["Accept"])
    return response


def subscribed_timeline(request):
    """What the accounts a member follows have posted, wherever they are hosted."""
    if not request.user.is_authenticated:
        return redirect("login")
    # An identity is minted only while ActivityPub is on, so an older member may have none: they
    # follow nobody.
    actor = getattr(request.user, "fediactor", None)
    following_ids = (
        list(
            actor.following.filter(state=FediFollowing.ACCEPTED).values_list(
                "remote_actor_id", flat=True
            )
        )
        if actor
        else []
    )
    # Nobody follows themselves: asked for, the reader's own account is read too, for posts written
    # here only.
    profile = getattr(request.user, "userprofile", None)
    shows_own_posts = bool(actor and profile and profile.feed_shows_own_posts)
    authors = [*following_ids, actor.actor_id] if shows_own_posts else following_ids
    return _feed_response(
        request,
        (
            _local_stream(request.user, actor__actor_id__in=authors).filter(
                readable(request.user, owner="actor__user")
            ),
            _remote_stream(request.user, authors=following_ids, reader=request.user),
            shared_rows(following_ids, page_window(request, TIMELINE_PAGE_SIZE), request.user),
        ),
        "subscribed",
        shows_own_posts=shows_own_posts,
    )


def local_timeline(request):
    """Everything posted on this server, whoever wrote it."""
    return _feed_response(
        request, (_local_stream(request.user, visibility="public", widely=True),), "local"
    )


def network_timeline(request):
    """Everything this server has, wherever it came from, its own posts included.

    Kept to films and series, or one chatty followed account would hand everyone everything.
    """
    return _feed_response(
        request,
        (
            _local_stream(request.user, visibility="public", widely=True).filter(
                about_a_title=True
            ),
            _remote_stream(request.user, listed=True, about_a_title=True, widely=True),
        ),
        "network",
    )


def tag_timeline(request, name):
    """What is filed under one hashtag, the address every hashtag we publish names.

    Open to anyone; peers' posts only if listed and about a title; ``#Movie`` redirects.
    """
    key = hashtag_key(name)
    if not key or any(ch.isspace() for ch in key):
        raise Http404
    if key != name:
        return redirect("tag_timeline", name=key, permanent=True)
    if key in hidden_hashtags():
        # The page still answers: a link in somebody's post is not broken, it lists nothing here.
        return _feed_response(request, (), "tag", tag=key, hidden=True)
    filed = {"hashtags__contains": f" {key} "}
    streams = (
        _local_stream(request.user, visibility="public", widely=True, **filed),
        _remote_stream(request.user, listed=True, about_a_title=True, widely=True, **filed),
    )
    return _feed_response(request, streams, "tag", tag=key)


def remote_profile(request, actor_host, username):
    """Render a profile page for a remote ActivityPub actor.

    An unseen account is discovered by WebFinger, for signed-in visitors only.
    """

    if not settings.ACTIVITYPUB_ENABLED or is_suspended(f"https://{actor_host}/"):
        raise Http404

    reaches_out = may_reach_out(request)
    remote_actor = _cached_remote_actor(actor_host, username)
    if remote_actor is None:
        if not reaches_out:
            return redirect(log_in_first(request.get_full_path()))
        actor_id, actor_data, _display, _avatar = discover_actor(username, actor_host)
        if is_suspended(actor_id):
            raise Http404
        defaults = actor_defaults(actor_id, actor_data)
        # The page prints something under the avatar: the handle will do.
        defaults["display_name"] = defaults["display_name"] or username
        remote_actor, _ = FediRemoteActor.objects.update_or_create(id=actor_id, defaults=defaults)
    # The handle's domain need not be the server's: the block is on the server.
    if is_suspended(remote_actor.id):
        raise Http404
    if reaches_out:
        schedule_revalidation([(remote_actor.id, FediRemoteState.ACTOR)])
    if reaches_out and sync_is_due(remote_actor):
        # Both the profile and the outbox are a network walk, never inline.
        _queue(sync_remote_actor_task, remote_actor.id)

    # An account that keeps no shelves (a Mastodon one) has no tabs here, but its posts naming a
    # title, and answers in threads from one, are still read.
    about_titles_only = not remote_actor.publishes_entries
    controls = account_controls(request.user, remote_actor.id)
    # Across a block nothing of theirs is read, and a shelf would be an empty grid.
    shelved = not about_titles_only and not controls["apart"]
    tab = request.GET.get("tab", "activity") if shelved else "activity"
    desired_action = {"watching": WATCHING, "watched": WATCHED, "watchlist": WATCHLIST}.get(tab)

    # Held here is not readable by all: a stranger is not the member the followers-only posts
    # reached.
    audiences = audiences_readable_by(request.user, remote_actor.id)
    notes = newest_per_note(
        without_removed(
            FediRemoteActivity.objects.filter(
                remote_actor=remote_actor,
                type__in=["Create", "Update"],
                payload__object__type="Note",
            )
        )
    ).filter(audience__in=audiences, **({"about_a_title": True} if about_titles_only else {}))
    # Each tab counts titles, as the grid below and a member's own page do.
    shelves = peer_shelves(remote_actor, audiences) if remote_actor.publishes_entries else {}
    counts = notes.aggregate(activity=Count("id"))
    for shelf_name in (WATCHING, WATCHED, WATCHLIST):
        counts[shelf_name] = len(shelves.get(shelf_name, ()))

    # Answers put nothing on a shelf: they belong to the activity tab.
    answered = FediReply.objects.readable_by(actor_of(request.user)).filter(
        author_actor_id=remote_actor.id, deleted_at__isnull=True
    )
    if about_titles_only:
        answered = answered.filter(under_a_post_about_a_title())
    counts["activity"] += answered.count()
    if shelved:
        counts["lists"] = readable_peer_lists(remote_actor, request.user).count()

    if tab == "lists":
        page_obj, next_page_url = page_of(
            request, peer_lists(remote_actor, request.user), POSTERS_PER_PAGE
        )
        if reaches_out:
            schedule_list_checks(page_obj)
        for row in page_obj:
            row.description_html = folded_marks(row.description)
            row.posters = preview_works(row)
            _reading, row.unreadable = how_far_read(row)
        response = _peer_tab_page(
            request,
            remote_actor,
            actor_host,
            username,
            "fedi/components/remote_list_rows.html",
            {"page_obj": page_obj, "next_page_url": next_page_url, "active_tab": tab},
            counts=counts,
            controls=controls,
        )
        # Unlisted is kept out of search engines on its author's page, which this page mirrors.
        if any(row.visibility != PUBLIC_AUDIENCE for row in page_obj):
            response["X-Robots-Tag"] = "noindex"
        return response
    on_shelf = desired_action and remote_actor.publishes_entries
    shelf = shelf_view(request, tab) if on_shelf else None
    if on_shelf and shelf["view"] == POSTERS:
        shown, shelf = read_shelf(request, tab, shelves[tab])
        page_obj, next_page_url = page_of(request, shown, POSTERS_PER_PAGE)
        return _peer_tab_page(
            request,
            remote_actor,
            actor_host,
            username,
            "users/components/poster_card_list.html",
            {
                "page_obj": page_obj,
                "next_page_url": next_page_url,
                "active_tab": tab,
                "shelf": shelf,
            },
            counts=counts,
            controls=controls,
        )

    rows = notes.filter(action=desired_action) if desired_action else notes
    posts = (
        rows.annotate(at=Coalesce("published_at", "created_at"))
        .order_by("-at")
        .values("id", "payload", "at", "audience", "listed")
    )
    # Narrowed to one shelf the tab lists entries, which an answer is not; otherwise streams merge
    # as in the feed.
    streams = (
        (posts,)
        if desired_action
        else (
            posts,
            answer_rows(
                remote_actor.id,
                page_window(request, TIMELINE_PAGE_SIZE),
                actor_of(request.user),
                about_titles=about_titles_only,
            ),
        )
    )
    page_obj, next_page_url = page_of(
        request,
        merge_newest_first(streams, request, TIMELINE_PAGE_SIZE, key="at"),
        TIMELINE_PAGE_SIZE,
    )

    objs = [act["payload"].get("object", {}) for act in page_obj.object_list]
    page = _read_page_of_notes(request, [(remote_actor.id, obj) for obj in objs])
    author = {}
    with costing_only_the_note({"id": remote_actor.id}):
        author = remote_author(
            remote_actor.id,
            remote_actor.username,
            display_name=remote_actor.display_name,
            avatar=remote_actor.avatar_url,
        )
    activities = [
        build_card(
            obj,
            **page.card_fields(remote_actor.id, address_in(obj.get("id"))),
            created=act["at"],
            visibility=reach_of(act["audience"], listed=act["listed"]),
            author=author,
            local_url=act.get("local_url")
            or (reverse("remote_note", args=[act["id"]]) if act.get("id") else ""),
        )
        for act, obj in zip(page_obj.object_list, objs, strict=True)
    ]
    guard(activities, request.user)

    context = {
        "remote_actor": remote_actor,
        **_peer_links(remote_actor),
        "summary_html": mark_safe(remote_actor.summary),
        "activities": activities,
        "page_obj": page_obj,
        "next_page_url": next_page_url,
        "active_tab": tab,
        "shelf": shelf,
        "counts": counts,
        **_reading_state(remote_actor),
        "follow": _remote_follow_panel(request, actor_host, username, actor_id=remote_actor.id),
        "controls": controls,
        "show_lists": shelved,
    }
    response = paged_render(
        request,
        "fedi/remote_profile.html",
        "moviebuff/partials/activity_feed.html",
        context,
    )
    # A post its author kept off the timelines is kept out of search engines here too.
    if any(card["visibility"] != PUBLIC_AUDIENCE for card in activities):
        response["X-Robots-Tag"] = "noindex"
    return response


def _reading_state(remote_actor):
    """Say how much of a peer's account this server has actually read.

    A silent page would claim a half-read account is all there is.
    """
    never_synced = remote_actor.publishes_entries and remote_actor.last_synced_at is None
    return {
        "never_synced": never_synced,
        "still_reading": remote_actor.publishes_entries
        and not remote_actor.outbox_complete
        and not never_synced,
    }


def _peer_links(remote_actor) -> dict:
    """What a peer's profile links to, off columns that also hold what predates the check."""
    return {
        "avatar_link": peer_link(remote_actor.avatar_url),
        "profile_link": peer_link(remote_actor.profile_url),
    }


def _peer_tab_page(
    request, remote_actor, actor_host, username, fragment, tab_context, *, counts, controls
):
    """Draw one of a peer's shelves, or their lists, as a member's own page draws it.

    Reached only for an account whose entries are read, with no block between.
    """
    return paged_render(
        request,
        "fedi/remote_profile.html",
        fragment,
        {
            "remote_actor": remote_actor,
            **_peer_links(remote_actor),
            "summary_html": mark_safe(remote_actor.summary),
            "activities": [],
            "shelf": None,
            **tab_context,
            "counts": counts,
            **_reading_state(remote_actor),
            "follow": _remote_follow_panel(request, actor_host, username, actor_id=remote_actor.id),
            "controls": controls,
            "show_lists": True,
        },
    )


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


def _cached_remote_actor(actor_host, username):
    """Return what this server already knows about a handle, if anything.

    Case-insensitive; can still miss when a domain delegates WebFinger to another host.
    """
    return FediRemoteActor.objects.filter(
        host__iexact=actor_host, username__iexact=username
    ).first()


def _resolve_remote_actor(actor_host, username):
    """Return the actor IRI, skipping WebFinger when the actor is already known.

    The profile page caches the actor before the button is shown.
    """
    known = _cached_remote_actor(actor_host, username)
    if known:
        return known.id
    actor_id, _data, _display, _avatar = discover_actor(username, actor_host)
    return actor_id


def safe_next(request):
    """Return the caller's ``next``, sent or asked with, when it points back into this site."""
    candidate = request.POST.get("next") or request.GET.get("next", "")
    if candidate and url_has_allowed_host_and_scheme(
        candidate,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return iri_to_uri(candidate)
    return ""


def _follow_response(request, panel, redirect_to, *, message=None, level=messages.SUCCESS):
    """Swap the button in place for HTMX, otherwise redirect with a toast."""
    if request.headers.get("HX-Request"):
        return render(request, "fedi/components/follow_button.html", {"follow": panel})
    if message:
        messages.add_message(request, level, message)
    # A follow acted on from a list belongs back on that list.
    return redirect(safe_next(request) or redirect_to)


@login_required
@require_POST
def follow_user(request, username):
    """Follow a local user: recorded at once, or a ``Follow`` sent for a remote target."""

    User = get_user_model()
    target = get_object_or_404(User, username=username)
    sent = create_following(request.user.fediactor, target.fediactor.actor_id)
    panel = _local_follow_panel(request, target)
    if sent is None:
        return _follow_response(
            request,
            panel,
            reverse("actor", args=[username]),
            message=_("%(handle)s does not accept anything from this account.")
            % {"handle": panel["handle"]},
            level=messages.ERROR,
        )
    said = (
        _("Follow request sent to %(handle)s.")
        if sent.state == FediFollowing.PENDING
        else _("You now follow %(handle)s.")
    )
    return _follow_response(
        request,
        panel,
        reverse("actor", args=[username]),
        message=said % {"handle": panel["handle"]},
    )


@login_required
@require_POST
def unfollow_user(request, username):
    """Unfollow a local user, or take back a request still waiting on them."""

    User = get_user_model()
    target = get_object_or_404(User, username=username)
    was_pending = request.user.fediactor.following.filter(
        remote_actor_id=target.fediactor.actor_id, state=FediFollowing.PENDING
    ).exists()
    delete_following(request.user.fediactor, target.fediactor.actor_id)
    panel = _local_follow_panel(request, target)
    said = (
        _("Follow request to %(handle)s withdrawn.")
        if was_pending
        else _("You no longer follow %(handle)s.")
    )
    return _follow_response(
        request,
        panel,
        reverse("actor", args=[username]),
        message=said % {"handle": panel["handle"]},
    )


@login_required
@require_POST
def follow_remote(request, actor_host, username):
    """Follow any remote ActivityPub actor.

    Recorded, then a worker sends the ``Follow``: the answer never waits on the remote server.
    """

    if is_suspended(f"https://{actor_host}/"):
        raise Http404
    actor_id = _resolve_remote_actor(actor_host, username)
    if is_suspended(actor_id):
        raise Http404
    sent = create_following(request.user.fediactor, actor_id)
    panel = _remote_follow_panel(request, actor_host, username, actor_id=actor_id)
    if sent is None:
        # Their server has already said it carries nothing between the two: sending would show a
        # request pending for ever.
        return _follow_response(
            request,
            panel,
            reverse("remote_profile", args=[actor_host, username]),
            message=_("%(handle)s does not accept anything from this account.")
            % {"handle": panel["handle"]},
            level=messages.ERROR,
        )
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
    remote_actor = FediRemoteActor.objects.filter(host=actor_host, username=username).first()
    if remote_actor is None:
        raise Http404
    panel = _remote_follow_panel(request, actor_host, username, actor_id=remote_actor.id)
    return render(request, "fedi/components/follow_button.html", {"follow": panel})


NODEINFO_SCHEMA = "http://nodeinfo.diaspora.software/ns/schema/"
# Identity of the software, not the instance: schema ``^[a-z0-9-]+$``; peers match on it to spot a
# sibling.
NODEINFO_SOFTWARE_NAME = "moviebuff"
NODEINFO_REPOSITORY = REPOSITORY
NODEINFO_HOMEPAGE = REPOSITORY


def _nodeinfo_active_users(since):
    """Count local accounts that published anything since ``since``."""
    return (
        FediActivity.objects.filter(created_at__gte=since, deleted_at__isnull=True)
        .values("actor__user_id")
        .distinct()
        .count()
    )


def _nodeinfo_document(version):
    """Build the NodeInfo document for schema ``version``."""
    User = get_user_model()
    now = timezone.now()
    software = {
        "name": NODEINFO_SOFTWARE_NAME,
        "version": str(running_version()),
    }
    if version == "2.1":
        # 2.0 pins additionalProperties to false; these two came with 2.1.
        software["repository"] = NODEINFO_REPOSITORY
        software["homepage"] = NODEINFO_HOMEPAGE
    return {
        "version": version,
        "software": software,
        # "neodb" is not in NodeInfo's protocol enum: it is how NeoDB and siblings recognise film
        # and TV catalogues.
        "protocols": ["activitypub", "neodb"],
        "services": {"inbound": [], "outbound": []},
        "openRegistrations": registration_mode() != RegistrationMode.CLOSED,
        "usage": {
            "users": {
                "total": User.objects.count(),
                "activeMonth": _nodeinfo_active_users(now - timedelta(days=30)),
                "activeHalfyear": _nodeinfo_active_users(now - timedelta(days=180)),
            },
            "localPosts": FediActivity.objects.filter(
                type="Create", payload__object__type="Note", deleted_at__isnull=True
            ).count(),
        },
        "metadata": {
            "nodeName": settings.NODEINFO_NODE_NAME,
            "nodeDescription": settings.NODEINFO_NODE_DESCRIPTION,
            # From the deployment, so a canary (the dev mirror says "development") differs from the
            # instance it shadows.
            "nodeEnvironment": settings.DJANGO_ENV,
        },
    }


def _nodeinfo_response(version):
    """Serve a NodeInfo document under the content type its schema calls for."""
    response = shared(JsonResponse(_nodeinfo_document(version)))
    response["Content-Type"] = f'application/json; profile="{NODEINFO_SCHEMA}{version}#"'
    return response


@open_to_browsers
def nodeinfo_wellknown(request):
    """Point discovery at the NodeInfo documents this server serves."""
    if not settings.ACTIVITYPUB_ENABLED:
        raise Http404
    data = {
        "links": [
            {
                "rel": f"{NODEINFO_SCHEMA}2.1",
                "href": request.build_absolute_uri(reverse("nodeinfo_2_1")),
            },
            {
                "rel": f"{NODEINFO_SCHEMA}2.0",
                "href": request.build_absolute_uri(reverse("nodeinfo_2_0")),
            },
        ]
    }
    return shared(JsonResponse(data))


@open_to_browsers
def nodeinfo_2_1(request):
    """Expose NodeInfo 2.1 metadata."""
    if not settings.ACTIVITYPUB_ENABLED:
        raise Http404
    return _nodeinfo_response("2.1")


@open_to_browsers
def nodeinfo_2_0(request):
    """Expose NodeInfo 2.0 metadata (compat)."""
    if not settings.ACTIVITYPUB_ENABLED:
        raise Http404
    return _nodeinfo_response("2.0")


def moviebuff_wellknown(request):
    """Optional simple well-known for MovieBuff software identification."""
    data = {"software": "moviebuff"}
    return JsonResponse(data)


HOST_META_TYPES = ["application/xrd+xml", "application/json", "application/jrd+json"]
HOST_META = """<?xml version="1.0" encoding="UTF-8"?>
<XRD xmlns="http://docs.oasis-open.org/ns/xri/xrd-1.0">
  <Link rel="lrdd" template={template}/>
</XRD>
"""


@open_to_browsers
def host_meta(request, as_json=False):
    """Point at WebFinger for the servers that look for it there first (RFC 6415), as Mastodon."""
    if not settings.ACTIVITYPUB_ENABLED:
        raise Http404
    template = f"{absolute_url(reverse('webfinger'))}?resource={{uri}}"
    if as_json or "json" in (request.get_preferred_type(HOST_META_TYPES) or ""):
        response = JsonResponse({"links": [{"rel": "lrdd", "template": template}]})
    else:
        response = HttpResponse(
            HOST_META.format(template=quoteattr(template)),
            content_type="application/xrd+xml; charset=utf-8",
        )
    if not as_json:
        patch_vary_headers(response, ["Accept"])
    return shared(response)


@open_to_browsers
def webfinger(request):
    """Return a minimal WebFinger JRD for a local ActivityPub actor."""
    if not settings.ACTIVITYPUB_ENABLED:
        raise Http404

    resource = request.GET.get("resource")
    if not resource:
        raise Http404

    if resource.startswith("acct:"):
        match = re.match(r"^acct:([^@]+)@([^@]+)$", resource)
        if not match:
            raise Http404
        username, domain = match.groups()
    else:
        parsed = urlparse(resource)
        if parsed.scheme != "https":
            raise Http404
        domain = parsed.hostname
        if parsed.path.rstrip("/") == reverse("instance_actor"):
            username = FediInstanceActor.username()
        else:
            match = re.match(r"^/(?:users|user)/([^/]+)/?", parsed.path)
            if not match:
                raise Http404
            username = match.group(1)

    host = urlparse(settings.ACTIVITYPUB_DOMAIN.rstrip("/")).hostname
    # Host names and, as on Mastodon, account names are matched whatever their case.
    if (domain or "").lower() != host:
        raise Http404
    if username.lower() == FediInstanceActor.username():
        # The server's own actor, whose name no member may take: peers ask here who signed.
        return _instance_jrd(
            f"acct:{username.lower()}@{host}"
            if resource.startswith("acct:")
            else absolute_url(reverse("instance_actor"))
        )

    user = _member_named(username)
    if user is None:
        raise Http404

    profile = get_or_create_profile(user)
    if not profile.fedi_enabled or not profile.fedi_discoverable:
        raise Http404

    # Answered in the member's own spelling, whatever the peer asked with.
    username = user.username
    actor_url = absolute_url(reverse("actor", args=[username]))
    profile_url = absolute_url(reverse("user_profile_legacy", args=[username]))
    acct = f"acct:{username}@{host}"
    if resource.startswith("acct:"):
        subject, aliases = acct, [profile_url, actor_url]
    else:
        # Canonicalised to the actor URL (RFC 7033 §4.4.1).
        subject, aliases = actor_url, [profile_url, acct]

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
    return shared(JsonResponse(data, content_type="application/jrd+json"))


def _member_named(username: str):
    """Return the member ``username`` names, however a peer spelled its case."""
    return members_named([username]).get(username)


# How long a browser keeps a 301 to a member's spelling.
REDIRECT_KEPT_FOR = 24 * 60 * 60


def in_members_spelling(view: Callable[..., HttpResponse]) -> Callable[..., HttpResponse]:
    """Send a read of a member's address spelled in another case to theirs, query kept (301)."""

    @wraps(view)
    def read(request: HttpRequest, username: str, *args: Any, **kwargs: Any) -> HttpResponse:
        try:
            return view(request, username, *args, **kwargs)
        except Http404:
            member = _member_named(username) if request.method in ("GET", "HEAD") else None
            # A member hidden from others is not confirmed by another spelling either.
            if (
                member is None
                or member.username == username
                or get_or_create_profile(member).restriction in HIDDEN_RESTRICTIONS
            ):
                raise
        match = resolve(request.path_info)
        url = reverse(match.view_name, kwargs={**match.kwargs, "username": member.username})
        query = request.META.get("QUERY_STRING", "")
        response = HttpResponsePermanentRedirect(f"{url}?{query}" if query else url)
        # A name freed by an erasure can be taken again in another case.
        patch_cache_control(response, max_age=REDIRECT_KEPT_FOR)
        return response

    return read


def instance_actor(request: HttpRequest) -> JsonResponse:
    """Return this server's own actor, the one that signs what is fetched for nobody.

    Read unsigned, unredirected, as JSON only: a peer checking a signature takes nothing else.
    """
    if not settings.ACTIVITYPUB_ENABLED:
        raise Http404
    return JsonResponse(instance_actor_document(), content_type="application/activity+json")


def instance_actor_outbox(request: HttpRequest) -> JsonResponse:
    """Return the outbox of the server's own actor, which publishes nothing."""
    if not settings.ACTIVITYPUB_ENABLED:
        raise Http404
    data = {
        "@context": ["https://www.w3.org/ns/activitystreams"],
        "id": absolute_url(reverse("instance_actor_outbox")),
        "type": "OrderedCollection",
        "totalItems": 0,
        "orderedItems": [],
    }
    return JsonResponse(data, content_type="application/activity+json")


def _instance_jrd(subject: str) -> JsonResponse:
    """Return the WebFinger answer for the server's own actor."""
    actor_url = absolute_url(reverse("instance_actor"))
    data = {
        "subject": subject,
        "aliases": [actor_url],
        "links": [{"rel": "self", "type": "application/activity+json", "href": actor_url}],
    }
    return shared(JsonResponse(data, content_type="application/jrd+json"))


@in_members_spelling
def actor(request, username):
    """Return an ActivityPub Person or HTML profile for a local user."""
    User = get_user_model()
    user = get_object_or_404(User, username=username)
    profile = get_or_create_profile(user)

    if not wants_activitypub(request):
        from users.views import user_profile as html_user_profile

        # One address, two representations: caches must vary on what was asked for.
        response = html_user_profile(request, username)
        patch_vary_headers(response, ["Accept"])
        return response

    if not settings.ACTIVITYPUB_ENABLED or not profile.fedi_enabled:
        raise Http404

    data = actor_document(user, profile=profile, actor=user.fediactor)

    response = shared(JsonResponse(data, content_type="application/activity+json"))
    response["Vary"] = "Accept"
    log_evt(
        "actor.get",
        accept_header=request.META.get("HTTP_ACCEPT", ""),
        content_type="application/activity+json",
        vary_accept=True,
        actor_id=data["id"],
        inbox=data["inbox"],
        outbox=data["outbox"],
        followers=data["followers"],
        following=data["following"],
        public_key_id=data["publicKey"]["id"],
        status=200,
        match_actor_href=True,
    )
    return response


@in_members_spelling
@signed_reads_budgeted
def outbox(request, username):
    """Return a paginated outbox for a local user."""
    if not settings.ACTIVITYPUB_ENABLED:
        raise Http404

    User = get_user_model()
    user = get_object_or_404(User, username=username)
    profile = get_or_create_profile(user)
    if is_suspended_member(user):
        raise Http404
    if not wants_activitypub(request):
        # An outbox is for other servers; a reader wants the account's page. The redirect must still
        # say it is one of two answers this address gives, or a cache hands it to the next peer.
        response = redirect(f"{reverse('actor', args=[username])}?tab=activity")
        patch_vary_headers(response, ["Accept"])
        return response

    if not profile.fedi_enabled:
        raise Http404

    actor = user.fediactor
    signer = signer_for(request)
    # Empty rather than missing, as Mastodon answers a reader the account blocks.
    kept_out = reads_nothing_of(actor, signer)
    if kept_out:
        shown = ()
    elif signer and follows_from_afar(signer, actor):
        shown = FOR_A_FOLLOWER
    else:
        shown = OPEN_VISIBILITIES
    activities = actor.activities.filter(deleted_at__isnull=True, visibility__in=shown).order_by(
        "-created_at"
    )
    outbox_url = absolute_url(reverse("outbox", args=[username]))
    total = activities.count()
    page = request.GET.get("page")

    if page:
        page = page_number(page)
        last_page = max(1, ceil(total / PAGE_SIZE)) if total else 1
        start = (page - 1) * PAGE_SIZE
        end = start + PAGE_SIZE
        items = served([as_first_sight(a.payload, a.ap_id) for a in activities[start:end]])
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
        return as2(data, signer=signer or kept_out)

    last_page = max(1, ceil(total / PAGE_SIZE)) if total else 1
    data = {
        "@context": ["https://www.w3.org/ns/activitystreams"],
        "id": outbox_url,
        "type": "OrderedCollection",
        "totalItems": total,
        "first": f"{outbox_url}?page=1",
        "last": f"{outbox_url}?page={last_page}",
    }
    return as2(data, signer=signer or kept_out)


def _wants_collection_json(request) -> bool:
    """Return True when a peer asks a follow collection for its wire form."""
    accept = request.META.get("HTTP_ACCEPT", "")
    return "application/activity+json" in accept or "application/ld+json" in accept


def _ask_after_unknown_accounts(rows) -> None:
    """Have a worker read the profile of each account in ``rows`` never kept here.

    Asked once; the sweep keeps at it, so reopening costs one query.
    """
    unknown = {normalize_ap_id(row["actor_id"]) for row in rows if not row["known"]}
    if not unknown:
        return
    asked = set(
        FediRemoteState.objects.filter(kind=FediRemoteState.ACTOR, ap_id__in=unknown).values_list(
            "ap_id", flat=True
        )
    )
    schedule_revalidation((actor_id, FediRemoteState.ACTOR) for actor_id in sorted(unknown - asked))


def _follow_collection_page(request, username, *, kind):
    """Render the readable side of a followers or following collection."""
    User = get_user_model()
    user = get_object_or_404(User, username=username)
    profile = get_or_create_profile(user)
    is_owner = request.user.is_authenticated and request.user == user
    # A member who left the Fediverse keeps their own lists and shows nobody else; requests are
    # theirs alone. A suspended one shows nothing.
    if (not profile.fedi_enabled or kind == REQUESTS or is_suspended_member(user)) and not is_owner:
        raise Http404

    actor = getattr(user, "fediactor", None)
    rows = follow_rows(actor, kind, include_pending=is_owner)
    page_obj, next_page_url = page_of(request, rows, FOLLOW_LIST_PAGE_SIZE)
    if may_reach_out(request):
        _ask_after_unknown_accounts(page_obj.object_list)
    here = request.get_full_path()
    relations = relations_of(request.user, [r["actor_id"] for r in page_obj.object_list])
    for row in page_obj.object_list:
        # The member's own say: let in or turn away who asks, and send away who is there.
        row["answer"] = is_owner and kind == REQUESTS
        row["removable"] = is_owner and kind == FOLLOWERS
        row["follow"] = (
            None
            if not row["actionable"] or row["answer"]
            else follow_offer(
                request.user,
                row["actor_id"],
                row["handle"],
                next_url=here,
                relation=relations.get(row["actor_id"]),
                approves=row["approves"],
            )
        )
    return paged_render(
        request,
        "fedi/follow_list.html",
        "fedi/components/follow_rows.html",
        {
            "profile_user": user,
            "active_tab": kind,
            "rows": page_obj.object_list,
            "page_obj": page_obj,
            "next_page_url": next_page_url,
            "is_owner": is_owner,
            "approves_followers": profile.approves_followers,
            "counts": follow_counts(actor, include_pending=is_owner),
        },
    )


@login_required
def follow_requests(request: HttpRequest, username: str) -> HttpResponse:
    """Show a member who has asked to follow them, to answer each one."""
    if not settings.ACTIVITYPUB_ENABLED:
        raise Http404
    return _follow_collection_page(request, username, kind=REQUESTS)


def _own_actor(request, username):
    """Return the identity of the member at ``username``, if it is the one asking."""
    if request.user.username != username:
        raise Http404
    actor = getattr(request.user, "fediactor", None)
    if actor is None:
        raise Http404
    return actor


@require_POST
@login_required
def answer_follow_request(request: HttpRequest, username: str) -> HttpResponse:
    """Let in, or turn away, an account that asked to follow this member."""
    actor = _own_actor(request, username)
    back = safe_next(request) or reverse("follow_requests", args=[username])
    form = FollowAnswerForm(request.POST)
    if not form.is_valid():
        messages.error(request, " ".join(e for errors in form.errors.values() for e in errors))
        return redirect(back)
    asking = form.cleaned_data["actor_id"]
    if form.cleaned_data["answer"] == "accept":
        done = accept_follower(actor, asking)
        said = _("Follow request accepted.")
    else:
        done = turn_away(actor, asking, pending_only=True)
        said = _("Follow request refused.")
    if done:
        messages.success(request, said)
    else:
        messages.info(request, _("That request has already been answered or withdrawn."))
    return redirect(back)


@require_POST
@login_required
def remove_follower(request: HttpRequest, username: str) -> HttpResponse:
    """Stop an account from following this member, without blocking it."""
    actor = _own_actor(request, username)
    form = FollowerForm(request.POST)
    if form.is_valid() and turn_away(actor, form.cleaned_data["actor_id"]):
        messages.success(request, _("Follower removed."))
    else:
        messages.info(request, _("That account no longer follows you."))
    return redirect(safe_next(request) or reverse("followers", args=[username]))


@in_members_spelling
def shelf(request, username, shelf):
    """Serve one member's shelf as the collection of what is on it.

    Unpaginated: a standing nobody can page through is useless to a peer that missed activities.
    """
    if not settings.ACTIVITYPUB_ENABLED:
        raise Http404
    shelf_state = WIRE_TO_SHELF_STATE.get(shelf)
    if shelf_state is None:
        raise Http404("No such shelf")
    user = get_object_or_404(get_user_model(), username=username)
    if is_suspended_member(user):
        raise Http404
    profile = getattr(user, "userprofile", None)
    # A member who publishes nothing has no public standing: served empty, as for a reader kept from
    # them.
    kept_out = bool(profile and profile.fedi_enabled) and refused(request, user.fediactor)
    published = profile and profile.fedi_enabled and not kept_out
    items = shelf_items(user, shelf_state) if published else []
    url = absolute_url(reverse("shelf", args=[username, shelf]))
    data = {
        "@context": ["https://www.w3.org/ns/activitystreams"],
        "id": url,
        "type": "OrderedCollection",
        "attributedTo": absolute_url(reverse("actor", args=[username])),
        "totalItems": len(items),
        "orderedItems": items,
    }
    response = JsonResponse(data, content_type="application/activity+json")
    return shaped_by_signer(response, refused=kept_out)


@in_members_spelling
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
        raise Http404 from None

    profile = get_or_create_profile(user)
    if not profile.fedi_enabled or is_suspended_member(user):
        raise Http404

    actor = user.fediactor
    followers_url = absolute_url(reverse("followers", args=[username]))
    followers_qs = actor.followers.filter(state=FediFollower.ACCEPTED).order_by("-created_at")
    kept_out = refused(request, actor)
    if kept_out:
        followers_qs = followers_qs.none()
    total = followers_qs.count()
    page = request.GET.get("page")

    if page:
        page = page_number(page)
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
        return shaped_by_signer(response, refused=kept_out)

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
    return shaped_by_signer(response, refused=kept_out)


@in_members_spelling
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
        raise Http404 from None

    profile = get_or_create_profile(user)
    if not profile.fedi_enabled or is_suspended_member(user):
        raise Http404

    actor = user.fediactor
    following_url = absolute_url(reverse("following", args=[username]))
    following_qs = actor.following.filter(state=FediFollowing.ACCEPTED).order_by("-created_at")
    kept_out = refused(request, actor)
    if kept_out:
        following_qs = following_qs.none()
    total = following_qs.count()
    page = request.GET.get("page")

    if page:
        page = page_number(page)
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
        return shaped_by_signer(response, refused=kept_out)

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
    return shaped_by_signer(response, refused=kept_out)


@signed_reads_budgeted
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
        raise Http404 from None

    # What was written for fewer than everyone answers its readers, and as though absent to anybody
    # else.
    signer = reader_for(
        request,
        actor=activity.actor,
        visibility=activity.visibility,
        named=addressed(activity.payload),
    )
    if activity.deleted_at:
        return HttpResponse(status=410)
    # Its own id still answers once its note is edited: as the Create of the note as it stands.
    return as2(served([as_first_sight(activity.payload, activity.ap_id)])[0], signer=signer)


def acting_actor(request):
    """Return the account acting, or ``None`` when it may not act out there.

    A member with federation off must not Like on somebody else's server.
    """
    if not request.user.is_authenticated:
        return None
    actor = getattr(request.user, "fediactor", None)
    if actor is None or not get_or_create_profile(request.user).fedi_enabled:
        return None
    return actor


def _action_bar(request, note_id: str, actor, *, oob: bool = False):
    """Render the strip of counts under a post.

    ``oob`` sends it beside another answer, so the reply count moves with the thread.
    """
    tally = reactions_for([note_id], actor).get(note_id, {})
    post = {
        "note_id": note_id,
        "permalink": _page_here_for(note_id),
        "replies": FediReply.objects.readable_by(actor_of(request.user))
        .filter(parent_note_id=note_id, deleted_at__isnull=True)
        .count(),
        **tally,
    }
    return render(
        request,
        "moviebuff/partials/activity_actions.html",
        {
            "post": post,
            "here": request.POST.get("next", ""),
            # The switch is not redrawn with the strip; naming it keeps the control on its own box.
            "say_id": f"say-{slugify(note_id)}",
            "oob": oob,
        },
    )


def _page_here_for(note_id: str) -> str:
    """Return this server's page for a post, whoever published it.

    An answer's address is this page plus an anchor, built from the same mapping.
    """
    return post_pages([note_id]).get(note_id, "")


def _toggle_reaction(request, kind: str):
    """Put a like or a boost on a post or take it back, and answer with the new counts."""
    if not settings.ACTIVITYPUB_ENABLED:
        raise Http404
    actor = acting_actor(request)
    if actor is None:
        raise Http404
    note_id = normalize_ap_id(request.POST.get("note_id", ""))
    try:
        if not take_reaction(actor, kind, note_id) and put_reaction(actor, kind, note_id) is None:
            raise Http404
    except NotOpenToAll:
        # Held and readable but not for everyone: the strip was drawn before its author narrowed it.
        # Redrawn, no boost.
        if not request.headers.get("HX-Request"):
            messages.error(request, NOT_PUBLIC_BOOST)

    if request.headers.get("HX-Request"):
        return _reaction_bar(request, note_id, actor)
    # Unscripted, the page is drawn again from where the reader was.
    back = request.POST.get("next", "")
    if not url_has_allowed_host_and_scheme(back, allowed_hosts=None):
        back = _page_here_for(note_id) or "/"
    return redirect(back)


def _reaction_bar(request, note_id: str, actor):
    """Render, in place, whichever strip the reaction that was put on it belongs to.

    The form says which shape it wore; checked like any address from outside.
    """
    answer = FediReply.objects.filter(ap_id=note_id, deleted_at__isnull=True).first()
    if answer is None:
        return _action_bar(request, note_id, actor)
    strip_replies([answer], actor)
    reply_to = request.POST.get("reply_to", "")
    if not url_has_allowed_host_and_scheme(reply_to, allowed_hosts=None):
        reply_to = ""
    return render(
        request,
        "moviebuff/partials/reply_actions.html",
        {"reply": answer, "here": request.POST.get("next", ""), "reply_to": reply_to},
    )


@require_POST
@login_required
def reply_post(request):
    """Answer a post, and put the reader back on the thread they answered in."""
    if not settings.ACTIVITYPUB_ENABLED:
        raise Http404
    actor = acting_actor(request)
    if actor is None:
        raise Http404

    form = ReplyForm(request.POST)
    if not form.is_valid():
        # Nothing was sent, so say what went wrong and give the words back.
        messages.error(
            request,
            " ".join(form.errors.get("content", [])) or _("That reply could not be sent."),
        )
        return redirect(
            safe_next(request)
            or _page_here_for(normalize_ap_id(request.POST.get("note_id", "")))
            or "/"
        )

    note_id = normalize_ap_id(form.cleaned_data["note_id"])
    try:
        reply = post_reply(
            actor,
            note_id,
            form.cleaned_data["content"],
            parent_reply=_answered_reply(form.cleaned_data.get("parent_reply"), note_id, actor),
            visibility=form.cleaned_data.get("visibility") or "",
            language=form.cleaned_data.get("language") or "",
        )
    except AnswerTooWide:
        # Said where there is a page: a scripted send loads it, as swapped into a thread the message
        # would land nowhere.
        messages.error(request, ANSWER_TOO_WIDE)
        back = safe_next(request) or _page_here_for(note_id) or "/"
        if request.headers.get("HX-Request"):
            response = HttpResponse(status=204)
            response["HX-Redirect"] = back
            return response
        return redirect(back)
    if reply is None:
        raise Http404
    if request.headers.get("HX-Request"):
        # The thread the answer joined and the count above it.
        return _thread_swap(request, note_id, actor, reply)
    messages.success(request, _("Your reply has been sent."))
    # An answer under a card in a feed returns to that feed; the box says which of the two it was.
    back = safe_next(request) or _page_here_for(note_id) or "/"
    return redirect(f"{back}#reply-{reply.id}")


def _pages_reaching(rows, reply_id: int) -> int:
    """Return how many pages of a thread it takes to reach one answer.

    An answer joins at the end: on a paged thread it would otherwise land off screen.
    """
    for index, row in enumerate(rows):
        if row.id == reply_id:
            return index // THREAD_PAGE_SIZE + 1
    return 1


def _thread_swap(request, note_id: str, actor, reply):
    """Answer a sent reply with the thread it joined, and the count above it."""
    full = request.POST.get("view") == "page"
    reader = actor_of(request.user)
    if full:
        rows = flatten_thread(_reply_tree(note_id, actor, reader=reader, reaches_out=True))
        pages = _pages_reaching(rows, reply.id)
        shown = rows[: THREAD_PAGE_SIZE * pages]
        next_page = pages + 1 if len(rows) > len(shown) else 0
    else:
        shown = replies_under([note_id], actor, reader=reader).get(note_id, [])
        next_page = 0

    post = known_post(note_id, reader=reader) or {"id": note_id}
    card = {
        **note_addresses(post, _page_here_for(note_id)),
        "thread": shown,
        "thread_next": next_page,
        "replies": FediReply.objects.readable_by(reader)
        .filter(parent_note_id=note_id, deleted_at__isnull=True)
        .count(),
    }
    # Folded over a post past the reader, but open: they just answered in it.
    about = build_card(post)
    guard([about], request.user)
    card["spoiler"] = about["spoiler"]
    thread = render_to_string(
        "moviebuff/partials/activity_replies.html",
        {"card": card, "here": request.POST.get("next", ""), "full": full, "unfolded": True},
        request=request,
    )
    counts = _action_bar(request, note_id, actor, oob=True)
    return HttpResponse(thread + counts.content.decode())


@require_POST
@login_required
def delete_reply(request):
    """Take back an answer of one's own, and tell the server it was sent to."""
    if not settings.ACTIVITYPUB_ENABLED:
        raise Http404
    actor = acting_actor(request)
    if actor is None:
        raise Http404

    form = ReplyDeleteForm(request.POST)
    if not form.is_valid():
        raise Http404
    reply = FediReply.objects.filter(id=form.cleaned_data["reply"]).first()
    # Someone else's answer or none: the same nothing; whose it is comes from the answer, not the
    # form.
    if reply is None or not withdraw_reply(actor, reply):
        raise Http404

    messages.success(request, _("Your reply has been deleted."))
    return redirect(safe_next(request) or _page_here_for(reply.parent_note_id) or "/")


@require_POST
@login_required
def like_post(request):
    """Like a post, or take the like back (ActivityStreams "Like")."""
    return _toggle_reaction(request, FediReaction.LIKE)


@require_POST
@login_required
def boost_post(request):
    """Boost a post to this account's followers, or take the boost back."""
    return _toggle_reaction(request, FediReaction.ANNOUNCE)


def _answered_reply(reply_id, note_id: str, actor):
    """Return the answer this one hangs from, or ``None`` when it hangs from the post.

    Only one already under that post and readable by ``actor``: a hidden field could nest anywhere.
    """
    if not reply_id:
        return None
    answered = (
        FediReply.objects.readable_by(actor)
        .filter(id=reply_id, parent_note_id=note_id, deleted_at__isnull=True)
        .first()
    )
    if answered is None:
        raise Http404
    return answered


def _reply_tree(note_id: str, viewer, *, reader, reaches_out: bool) -> list:
    """Return what was said back to a note, as roots each carrying its answers.

    An orphan shows at the root; a removed one is drawn as removed.
    """
    replies = list(
        FediReply.objects.readable_by(reader, removed_too=True)
        .filter(parent_note_id=note_id, deleted_at__isnull=True)
        .select_related("parent_reply")
        .order_by("published", "id")
    )
    if reaches_out:
        again = read_again(replies)
        schedule_revalidation(
            [(r.ap_id, FediRemoteState.REPLY) for r in replies if r.ap_id in again]
        )
    strip_replies(replies, viewer)

    nodes_by_id = {}
    roots = []
    for reply in replies:
        reply.child_nodes = []
        nodes_by_id[reply.id] = reply
    for reply in replies:
        parent = nodes_by_id.get(reply.parent_reply_id) if reply.parent_reply_id else None
        if parent is not None:
            parent.child_nodes.append(reply)
        else:
            roots.append(reply)
    return roots


def _thread_asked_for(request) -> int:
    """Return how many pages of the thread the reader has asked to see.

    A number in the address, so a link a reader can reload says how far down it is.
    """
    try:
        wanted = int(request.GET.get("replies", 1))
    except (TypeError, ValueError):
        return 1
    # A ceiling, as the number is the reader's to type: more than the walk brings back anyway.
    return max(1, min(wanted, 20))


def _thread_page(
    note_id: str, viewer, pages: int, *, reader, reaches_out: bool
) -> tuple[list, int]:
    """Return the conversation as far down as it was asked for, and what is left.

    The whole thread is read and cut: it holds sixty answers at most.
    """
    rows = []
    with costing_only_the_note(note_id):
        rows = flatten_thread(_reply_tree(note_id, viewer, reader=reader, reaches_out=reaches_out))
    shown = rows[: THREAD_PAGE_SIZE * pages]
    return shown, pages + 1 if len(rows) > len(shown) else 0


def _answered_card(obj: dict, reader, *, reaches_out: bool = False):
    """Return the post this one answers, as a card, when ``reader`` may read it.

    Nothing for an answer to an answer: it would put one author above a line naming another.
    """
    with costing_only_the_note(obj):
        target = answered_id(obj)
        if not target or FediReply.objects.filter(ap_id=target).exists():
            return None
        held = posts_held([target], reader=reader).get(target)
        if not held:
            return None
        note = held["note"]
        # Looked up, never created: a post somebody answered is not a reason to catalogue a film.
        movie_id = _movie_id_from_links(note)
        return build_card(
            note,
            movie=Movie.objects.filter(id=movie_id).first() if movie_id else None,
            author=held["author"],
            visibility=held["visibility"],
            local_url=held["href"] if not is_local_iri(target) else "",
            list_preview=list_previews([(held["by"], note)], reaches_out=reaches_out).get(
                (held["by"], target)
            ),
        )
    return None


def _kept_off(card: dict | None) -> bool:
    """Whether a card drawn on a page is of a post kept from search engines."""
    return card is not None and card["visibility"] != PUBLIC_AUDIENCE


def remote_note(request, activity_id):
    """Render a peer's post on a page of this server's own.

    Opening it queues a fetch of the answers, never waited on.
    """
    if not settings.ACTIVITYPUB_ENABLED:
        raise Http404

    asked_for = get_object_or_404(
        FediRemoteActivity.objects.select_related("remote_actor"), pk=activity_id
    )
    act = standing_post(asked_for)

    # An address is not a key: followers-only or named-readers posts answer only to those readers,
    # else as though not held.
    if not may_read_post(request.user, act):
        raise Http404

    obj = act.payload.get("object") or {}
    note_id = act.object_id or address_in(obj.get("id"))
    ask_for_thread(note_id, may_walk=lambda: may_reach_out(request))

    peer = act.remote_actor
    author = {}
    with costing_only_the_note(obj):
        author = remote_author(
            peer.id,
            peer.username,
            display_name=peer.display_name,
            avatar=peer.avatar_url,
        )
    card = build_card(
        obj,
        **_read_page_of_notes(request, [(peer.id, obj)], threads=False).card_fields(
            peer.id, note_id
        ),
        created=act.created_at,
        visibility=reach_of(act.audience, listed=act.listed),
        author=author,
        local_url=reverse("remote_note", args=[act.id]),
    )
    rows, next_page = _thread_page(
        note_id,
        acting_actor(request),
        _thread_asked_for(request),
        reader=actor_of(request.user),
        reaches_out=may_reach_out(request),
    )
    card["thread"] = rows
    card["thread_next"] = next_page
    # The walk asked for above is out fetching; the page redraws as answers come in.
    card["thread_walking"] = thread_walking(note_id)
    answered_card = _answered_card(obj, request.user, reaches_out=may_reach_out(request))
    guard([card, answered_card], request.user)
    response = render(
        request,
        "fedi/note.html",
        {
            "card": card,
            "note_id": note_id,
            "author_id": peer.id,
            "answered_card": answered_card,
        },
    )
    # Kept off the timelines is kept out of search engines too (pages are numbered: counting through
    # them is easy), and so is the post it answers, drawn above.
    if not act.listed or _kept_off(answered_card):
        response["X-Robots-Tag"] = "noindex"
    return response


@signed_reads_budgeted
def note_object(request, note_uuid):
    """Render a Note by its canonical object ID."""
    if not settings.ACTIVITYPUB_ENABLED:
        raise Http404

    note_id = absolute_url(reverse("note_object", args=[note_uuid]))
    act = local_note_activity(note_id)
    if not act:
        raise Http404
    # A post for fewer than everyone answers its readers only: the signed-in one on a page, the
    # signer as a document.
    obj = act.payload.get("object", {})
    if wants_activitypub(request):
        signer = reader_for(
            request, actor=act.actor, visibility=act.visibility, named=addressed(act.payload)
        )
        return as2(note_document(obj), signer=signer)
    if not may_read_ours(request.user, act):
        raise Http404

    # A post of ours holds only the answers addressed here; opening the page asks for the rest
    # (:mod:`fedi.services.threads`).
    ask_for_thread(note_id, may_walk=lambda: may_reach_out(request))
    movie = ensure_movie_from_note(obj)
    if not movie:
        mid = _movie_id_from_links(obj)
        movie = Movie.objects.filter(id=mid).first() if mid else None
    reply_count = (
        FediReply.objects.readable_by(actor_of(request.user))
        .filter(parent_note_id=note_id, deleted_at__isnull=True)
        .count()
    )
    rows, next_page = _thread_page(
        note_id,
        acting_actor(request),
        _thread_asked_for(request),
        reader=actor_of(request.user),
        reaches_out=may_reach_out(request),
    )

    owner = getattr(act.actor, "user", None)
    context = {
        "card": build_card(
            obj,
            movie=movie,
            created=act.created_at,
            replies=reply_count,
            visibility=act.visibility,
            author=local_author(
                getattr(owner, "username", ""),
                display_name=getattr(getattr(owner, "userprofile", None), "display_name", "") or "",
                avatar=getattr(getattr(owner, "userprofile", None), "avatar_url", "") or "",
            ),
            reactions=reactions_for([note_id], acting_actor(request)).get(note_id),
            answering=answering([obj], reader=request.user).get(note_id),
            thread=rows,
            list_preview=list_previews([("", obj)], reaches_out=False).get(("", note_id)),
        ),
        "note_id": note_id,
        "owner": owner,
        "movie_id": getattr(movie, "id", None),
        "answered_card": _answered_card(obj, request.user, reaches_out=may_reach_out(request)),
    }
    context["card"]["thread_next"] = next_page
    context["card"]["thread_walking"] = thread_walking(note_id)
    guard([context["card"], context["answered_card"]], request.user)

    response = render(request, "fedi/note.html", context)
    response["Vary"] = "Accept"
    # Kept off the timelines or to a few: kept out of search engines, and so is the post it answers.
    if act.visibility != Visibility.PUBLIC or _kept_off(context["answered_card"]):
        response["X-Robots-Tag"] = "noindex"
    return response


def _note_reader(request, note_id: str) -> str | None:
    """Return who the post of ours at ``note_id`` is read for, as :func:`reader_for` decides.

    A note's collection is no more open than the post it hangs from.
    """
    act = local_note_activity(note_id)
    if act is None:
        raise Http404
    return reader_for(
        request, actor=act.actor, visibility=act.visibility, named=addressed(act.payload)
    )


@signed_reads_budgeted
def note_likes(request, note_uuid):
    """Return the ``likes`` Collection for a local Note (ActivityPub §5.7)."""
    if not settings.ACTIVITYPUB_ENABLED:
        raise Http404

    accept = request.META.get("HTTP_ACCEPT", "")
    if "application/activity+json" not in accept and "application/ld+json" not in accept:
        raise Http404

    note_id = absolute_url(reverse("note_object", args=[note_uuid]))
    signer = _note_reader(request, note_id)

    likes = likes_of(note_id)
    data = {
        "@context": ["https://www.w3.org/ns/activitystreams"],
        "id": absolute_url(reverse("note_likes", args=[note_uuid])),
        "type": "Collection",
        "totalItems": len(likes),
        "items": likes,
    }
    return as2(data, signer=signer)


@signed_reads_budgeted
def note_shares(request, note_uuid):
    """Return the ``shares`` Collection for a local Note (ActivityPub §5.8)."""
    if not settings.ACTIVITYPUB_ENABLED:
        raise Http404

    accept = request.META.get("HTTP_ACCEPT", "")
    if "application/activity+json" not in accept and "application/ld+json" not in accept:
        raise Http404

    note_id = absolute_url(reverse("note_object", args=[note_uuid]))
    signer = _note_reader(request, note_id)

    shares = public_shares_of(note_id)
    data = {
        "@context": ["https://www.w3.org/ns/activitystreams"],
        "id": absolute_url(reverse("note_shares", args=[note_uuid])),
        "type": "Collection",
        "totalItems": len(shares),
        "items": shares,
    }
    return as2(data, signer=signer)


@signed_reads_budgeted
def note_replies(request, note_uuid):
    """Return the ``replies`` Collection for a local Note.

    Entries are addresses: serving others' words from ours would republish them.
    """
    if not settings.ACTIVITYPUB_ENABLED:
        raise Http404

    accept = request.META.get("HTTP_ACCEPT", "")
    if "application/activity+json" not in accept and "application/ld+json" not in accept:
        raise Http404

    note_id = absolute_url(reverse("note_object", args=[note_uuid]))
    signer = _note_reader(request, note_id)

    # Open answers only, as the collection is the same for every reader.
    answers = public_answers_of(note_id)
    replies_url = absolute_url(reverse("note_replies", args=[note_uuid]))
    if "page" in request.GET:
        # The one page a note's ``replies`` names as its ``first``.
        if page_number(request.GET["page"]) != 1:
            raise Http404
        data = {"id": f"{replies_url}?page=1", "type": "CollectionPage", "partOf": replies_url}
    else:
        data = {"id": replies_url, "type": "Collection", "totalItems": len(answers)}
    data = {"@context": ["https://www.w3.org/ns/activitystreams"], **data, "items": answers}
    return as2(data, signer=signer)


def note(request, activity_id):
    """Redirect to the canonical ``/notes/<uuid>`` permalink for this Note."""
    if not settings.ACTIVITYPUB_ENABLED:
        raise Http404

    activity_url = absolute_url(reverse("activity", args=[str(activity_id)]))
    try:
        activity = FediActivity.objects.get(ap_id=activity_url)
    except FediActivity.DoesNotExist:
        raise Http404 from None

    if activity.deleted_at:
        return HttpResponse(status=410)
    # A withdrawal or a boost served here carries no note of ours to open.
    if activity.type not in ("Create", "Update") or not may_read_ours(request.user, activity):
        raise Http404

    obj = activity.payload.get("object", {})
    note_id = obj.get("id")
    if note_id:
        return redirect(note_id)
    raise Http404


def _inbox_refusal(request):
    """Return the answer an inbox owes a delivery it will not read, if any."""
    if not settings.ACTIVITYPUB_ENABLED:
        raise Http404
    if request.method != "POST":
        return HttpResponse(status=405)
    if not is_activitypub_media_type(request.headers.get("Content-Type", "")):
        return HttpResponse(status=415)
    # Judged on the length declared: the body is read no further, and not before the rate limit.
    try:
        declared = int(request.headers.get("Content-Length") or 0)
    except ValueError:
        return HttpResponse(status=400)
    if declared > settings.FEDI_INBOX_MAX_BODY:
        return HttpResponse(status=413)
    ip = client_address(request)
    if not within_budget("fedi:inbox", ip, settings.FEDI_INBOX_RATELIMIT):
        return HttpResponse(status=429)
    key_id = parse_signature_header(request.headers.get("Signature", "")).get("keyId")
    if not key_id:
        # A signature in a scheme not read is no signature: a sender trying the newer one falls back
        # on a 401.
        return HttpResponse(status=401)
    # Fragment off, so a key named after its account (Mastodon's) finds its suspension.
    if is_suspended(key_id.split("#", 1)[0]):
        # Nothing from a suspended server or account is read; a 4xx tells a sender not to retry.
        return HttpResponse(status=403)
    # Read as it is kept and taken in later: UTF-8 text holding one JSON object.
    try:
        activity = json.loads(request.body.decode())
    except (ValueError, RecursionError):
        return HttpResponse(status=400)
    if not isinstance(activity, dict):
        return HttpResponse(status=400)
    return None


def _record_delivery(request, user) -> bool:
    """Store a delivery for one local account and queue its processing.

    Returns False when the account cannot receive it.
    """
    get_or_create_profile(user)
    actor = getattr(user, "fediactor", None)
    if not actor:
        return False
    canonicalize_local_actor(actor, save=True)
    rec = FediInboxActivity.objects.create(
        actor=actor,
        body=request.body.decode(),
        headers=dict(request.headers),
        method=request.method,
        path=request.get_full_path(),
    )
    process_inbox_activity.delay(rec.id)
    return True


@csrf_exempt
def shared_inbox(request):
    """Hand a delivery meant for the whole server to each account it is for.

    One copy (ActivityPub §7.1.3) costs one turn of the rate limit, whatever it reaches.
    """
    refusal = _inbox_refusal(request)
    if refusal is not None:
        return refusal

    activity = json.loads(request.body)
    accounts = recipients(activity)
    # An address spelled in another case names the same member: one delivery each.
    members = {member.pk: member for member in members_named(accounts).values()}
    delivered = sum(_record_delivery(request, member) for member in members.values())
    log_evt(
        "inbox.shared.routed",
        ap_type=activity.get("type", ""),
        recipients=len(accounts),
        delivered=delivered,
    )
    return HttpResponse(status=202)


@csrf_exempt
def inbox(request, username):
    """Queue processing of an inbound ActivityPub activity."""
    refusal = _inbox_refusal(request)
    if refusal is not None:
        return refusal
    # Taken in place, never redirected: the signature covers the path as it was sent.
    member = _member_named(username)
    if member is None or not _record_delivery(request, member):
        raise Http404
    return HttpResponse(status=202)


def stream(request):
    """Server-Sent Events stream for live updates."""
    if not getattr(settings, "FEDI_PUSH_UPDATES_ENABLED", False):
        raise Http404()
    response = StreamingHttpResponse(event_stream(), content_type="text/event-stream")
    response["Cache-Control"] = "no-cache"
    return response
