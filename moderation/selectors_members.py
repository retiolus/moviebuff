"""What the pages about our members read: who they are, what they posted, what was decided."""

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db.models import Count, F, IntegerField, OuterRef, Q, Subquery, Value
from django.db.models.functions import Coalesce, Lower
from django.urls import reverse
from django.utils.translation import gettext_lazy as _

from fedi.models import FediFollower, FediReply, FediReport
from fedi.services.spam import quoted_text
from fedi.services.tv import episode_code
from fedi.utils import absolute_url, actor_spellings
from lists.models import List
from movies.models import Watched, Watchlist
from tv.models import TvEpisode, TvProgress, TvSeason, TvWatch, TvWatchlist, TvWatchSession
from tv.selectors import published_as
from users.models import Restriction, UserProfile
from users.selectors_restrictions import restriction_in_force

from .models import AccountDecision, AccountNote, ModerationAction, Role

MEMBER_STATES = tuple(Restriction.values)
MEMBER_SORTS = ("joined", "name", "seen", "entries")
# Superusers hold no role row, yet stand above every role.
OWNER = "owner"
RECENT = 10
SNIPPET = 160

# What each kind of entry is called, which is also what a removal keeps of it.
ENTRY_LABELS = {
    "film": _("Movie viewing"),
    "film_watchlist": _("Movie on the watchlist"),
    "show_viewing": _("Series viewing"),
    "show_watchlist": _("Series on the watchlist"),
    "show_standing": _("Series standing"),
    "show_run": _("Episodes ticked in one sitting"),
    "list": _("List"),
    "answer": _("Answer"),
}


def _entry_sources():
    """What a member's entries are counted from: viewings, and what stands on the watchlists."""
    return (
        Watched.objects.all(),
        TvWatch.objects.all(),
        Watchlist.objects.live(),
        TvWatchlist.objects.live(),
    )


def _entries_counted():
    """How many entries each member made, one subquery per kind of entry."""
    total = Value(0)
    for source in _entry_sources():
        counted = (
            source.filter(user=OuterRef("pk")).order_by().values("user").annotate(n=Count("pk"))
        )
        total = total + Coalesce(
            Subquery(counted.values("n"), output_field=IntegerField()), Value(0)
        )
    return total


def member_list(*, state: str = "", words: str = "", role: str = "", sort: str = "joined"):
    """Return the members of this server, newest first unless ``sort`` says otherwise.

    ``role`` is :data:`OWNER` or a role's primary key; ``sort`` is one of
    :data:`MEMBER_SORTS`, an unknown one reading as the default.
    """
    members = get_user_model().objects.select_related("userprofile")
    if state in MEMBER_STATES:
        members = members.filter(userprofile__restriction=state)
    if words:
        members = members.filter(username__icontains=words)
    if role == OWNER:
        members = members.filter(is_superuser=True)
    elif role.isdigit():
        members = members.filter(staff_membership__role_id=int(role))
    if sort == "name":
        return members.order_by(Lower("username"), "pk")
    if sort == "seen":
        return members.order_by(F("last_login").desc(nulls_last=True), "-pk")
    if sort == "entries":
        return members.annotate(entries=_entries_counted()).order_by("-entries", "-pk")
    return members.order_by("-date_joined", "-pk")


def role_choices() -> list[tuple[str, str]]:
    """The roles a list of members can be narrowed to, highest first, keyed as the address is."""
    return [(str(pk), name) for pk, name in Role.objects.values_list("pk", "name")]


def member_of(username: str):
    """Return the member named ``username``, or ``None``."""
    return (
        get_user_model()
        .objects.select_related("userprofile", "fediactor")
        .filter(username=username)
        .first()
    )


def restriction_of(user) -> str:
    """How far ``user`` is kept back now, read from the database rather than a cached profile."""
    return UserProfile.objects.filter(user=user).values_list("restriction", flat=True).first() or ""


def actor_id_of(user) -> str:
    """Return the member's account address, whether or not an actor row exists for it.

    A server with federation off has no actor rows, yet its members are still
    reported, noted and found by the address they would have.
    """
    actor = getattr(user, "fediactor", None)
    if actor is not None:
        return actor.actor_id
    return absolute_url(reverse("actor", args=[user.get_username()]))


def member_for_actor(address: str):
    """Return the member whose account is ``address``, or ``None``."""
    return (
        get_user_model()
        .objects.select_related("userprofile", "fediactor")
        .filter(fediactor__actor_id__in=actor_spellings(address))
        .first()
    )


def reports_about(user):
    return FediReport.objects.filter(account__in=actor_spellings(actor_id_of(user)))


def open_reports_about_member(user) -> list:
    return list(reports_about(user).filter(resolved_at__isnull=True).order_by("created_at", "pk"))


def member_figures(user) -> dict:
    """How much the member has posted here, and who follows them."""
    actor = getattr(user, "fediactor", None)
    followers = (
        actor.followers.filter(state=FediFollower.ACCEPTED).values_list(
            "remote_actor_id", flat=True
        )
        if actor is not None
        else []
    )
    here = f"{settings.ACTIVITYPUB_DOMAIN.rstrip('/')}/"
    return {
        "entries": sum(source.filter(user=user).count() for source in _entry_sources()),
        "lists": List.objects.filter(owner=user).count(),
        "answers": FediReply.objects.filter(
            author_actor_id__in=actor_spellings(actor.actor_id), deleted_at__isnull=True
        ).count()
        if actor is not None
        else 0,
        "followers_here": sum(1 for who in followers if who.startswith(here)),
        "followers_elsewhere": sum(1 for who in followers if not who.startswith(here)),
        "reports_about": reports_about(user).count(),
    }


def decisions_of(user):
    return AccountDecision.objects.filter(member=user).select_related("appeal")


def notes_on(user):
    return AccountNote.objects.filter(actor_id=actor_id_of(user))


def member_history(user):
    """What the staff did about the member, oldest first."""
    return ModerationAction.objects.filter(target_ref=f"user:{user.pk}").order_by(
        "created_at", "pk"
    )


# --- The entries a moderator may take down ------------------------------------------------


def _subject_title(subject) -> str:
    if isinstance(subject, TvEpisode):
        season = subject.season
        code = episode_code(season.season_number, subject.episode_number)
        return f"{season.show.display_title} {code}"
    if isinstance(subject, TvSeason):
        return f"{subject.show.display_title} S{subject.season_number:02d}"
    return subject.display_title


def _text(html: str) -> str:
    return quoted_text(html)[:SNIPPET]


def _described(kind: str, entry) -> dict:
    """Say what ``entry`` is as the moderator is shown it, and as a removal keeps it."""
    if kind in ("film", "film_watchlist"):
        title, url = entry.movie.display_title, entry.movie.get_absolute_url()
    elif kind == "list":
        title, url = entry.title, entry.get_absolute_url()
    elif kind == "answer":
        title, url = _text(entry.content_html), entry.ap_id
    else:
        subject = entry.subject
        title, url = _subject_title(subject), subject.get_absolute_url()
    return {"kind": kind, "title": title, "url": url}


# The kinds of entry that carry a review of their own.
REVIEWED = ("film", "show_viewing")


def removable(kind: str, entry, *, review_only: bool = False) -> bool:
    """Whether a moderator has something to remove from ``entry``: its review, or its post."""
    review = getattr(entry, "review", "")
    if review_only:
        whole_post = kind == "show_viewing" and entry.rating is None and published_as(entry)
        return kind in REVIEWED and bool(review) and not whole_post
    return kind in ("list", "answer") or bool(entry.ap_object_id or review)


def entry_label(kind: str) -> str:
    """Name a kind of entry, lazily: it reads in the language it is finally drawn in."""
    return ENTRY_LABELS.get(kind, kind)


def _live_or_kept(queryset):
    """The rows still standing, and those taken back whose post still stands."""
    return queryset.filter(Q(removed_at__isnull=True) | ~Q(ap_object_id=""))


def _entries_of(user):
    """Return every kind of entry ``user`` made, as ``(kind, queryset, date column)``."""
    actor = getattr(user, "fediactor", None)
    answers = (
        FediReply.objects.filter(
            author_actor_id__in=actor_spellings(actor.actor_id), deleted_at__isnull=True
        )
        if actor is not None
        else FediReply.objects.none()
    )
    return [
        ("film", _live_or_kept(Watched.all_viewings.filter(user=user)).select_related("movie")),
        (
            "film_watchlist",
            _live_or_kept(Watchlist.objects.filter(user=user)).select_related("movie"),
        ),
        (
            "show_viewing",
            _live_or_kept(
                TvWatch.all_viewings.filter(user=user, swept_by__isnull=True).filter(
                    Q(session__isnull=True) | ~Q(ap_object_id="") | ~Q(review="")
                )
            ).select_related("show", "season__show", "episode__season__show"),
        ),
        (
            "show_watchlist",
            _live_or_kept(TvWatchlist.objects.filter(user=user)).select_related(
                "show", "season__show"
            ),
        ),
        (
            "show_standing",
            _live_or_kept(TvProgress.objects.filter(user=user, derived=False)).select_related(
                "show", "season__show"
            ),
        ),
        (
            "show_run",
            TvWatchSession.objects.filter(user=user)
            .exclude(ap_object_id="")
            .select_related("show", "season__show", "episode__season__show"),
        ),
        ("list", List.objects.filter(owner=user)),
        ("answer", answers),
    ]


def _when(kind: str, entry):
    if kind == "film":
        return entry.created_at or entry.watched_date
    if kind == "film_watchlist" or kind == "show_watchlist":
        return entry.added_date
    if kind == "show_viewing":
        return entry.created_at
    if kind == "show_standing":
        return entry.updated_at
    if kind == "show_run":
        return entry.last_tick_at
    if kind == "list":
        return entry.created_at
    return entry.published


def latest_entries(user) -> list[dict]:
    """The member's latest entries of every kind, newest first, each as ``ref`` and what it is."""
    found = []
    for kind, queryset in _entries_of(user):
        for entry in queryset.order_by("-pk")[:RECENT]:
            found.append(
                {
                    **_described(kind, entry),
                    "ref": f"{kind}:{entry.pk}",
                    "label": str(entry_label(kind)),
                    "when": _when(kind, entry),
                    "taken_back": getattr(entry, "removed_at", None) is not None,
                    "removable": removable(kind, entry),
                    "reviewed": removable(kind, entry, review_only=True),
                }
            )
    found.sort(key=lambda item: item["when"], reverse=True)
    return found[: RECENT * 3]


def entry_found(user, ref: str):
    """Return ``(kind, entry)`` for a ``kind:pk`` ref of an entry of the member, or ``None``."""
    kind, _sep, pk = ref.partition(":")
    if not pk.isdigit():
        return None
    for known, queryset in _entries_of(user):
        if known == kind:
            entry = queryset.filter(pk=int(pk)).first()
            return (kind, entry) if entry is not None else None
    return None


def entry_description(kind: str, entry) -> dict:
    return {**_described(kind, entry), "ref": f"{kind}:{entry.pk}"}


def _spellings(note_ids) -> set[str]:
    spelled = set()
    for note_id in note_ids:
        spelled |= actor_spellings(note_id)
    return spelled


def entries_named(user, note_ids) -> list[tuple[str, object]]:
    """Return the member's entries the notes ``note_ids`` stand for, one per entry, in order.

    Notes this server holds no entry of, or of somebody else's, are left out.
    """
    wanted = list(dict.fromkeys(note_ids))
    spellings = _spellings(wanted)
    found = []
    for kind, queryset in _entries_of(user):
        if kind == "list":
            found += [
                (kind, row)
                for row in queryset.filter(fedi_note_uuid__isnull=False)
                if any(str(row.fedi_note_uuid) in note_id for note_id in wanted)
            ]
        elif kind == "answer":
            found += [(kind, row) for row in queryset.filter(ap_id__in=spellings)]
        else:
            found += [(kind, row) for row in queryset.filter(ap_object_id__in=spellings)]
    return found


# --- What the member reads of their own standing -------------------------------------------


def standing_notice(user, columns) -> dict | None:
    """Say what a signed-in member is to be told on every page, or ``None`` for nothing.

    ``columns`` is what ``users.middleware.profile_columns`` read of their profile:
    language, restriction, and when it ends. A restriction counts only while it
    holds; a decision counts until the member has opened the page that lists it.
    """
    if columns is None:
        return None
    restriction = restriction_in_force(columns[1], columns[2])
    unseen = AccountDecision.objects.filter(member=user, seen_at__isnull=True).exists()
    if not restriction and not unseen:
        return None
    return {"restriction": restriction, "ends_at": columns[2], "unseen": unseen}
