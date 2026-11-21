"""Federate a member's TV entries, the way movies/signals.py federates a film's.

The views write plain rows; these receivers turn a change into an ActivityPub
note and hand it to the fanout. Three tables reach the wire — a
:class:`TvWatchlist` says what a member means to watch, a :class:`TvProgress`
says they have given up on something, and a :class:`TvWatch` carries a viewing —
and all three reuse the one note builder, each linking the activity it emitted so
a later correction is an ``Update`` of the same note.

What a row's disappearance means is decided before it gets here, by
:func:`moviebuff.shelf_rows.retract`: a row **destroyed** is a gesture that never really
happened — a slip caught inside the correction window, or a member asking for
their note to go — and its ``post_delete`` publishes the ``Delete``. A row
**marked removed** is a gesture that did happen and is over, so it is still there,
no receiver fires, and the note stays where it was published. Changing one's mind
months later is not a reason to reach into everybody else's server and unsay
something that was true when it was said.

One silence is deliberate on top of that: a standing counted from the episodes
underneath publishes nothing — neither when it is written nor when it is taken
back. The viewing that got there is the statement, and saying it twice would be
one note too many.
"""

import mimetypes
from uuid import uuid4

from django.conf import settings
from django.db import transaction
from django.db.models.signals import post_delete, post_save, pre_save
from django.dispatch import receiver
from django.urls import reverse
from django.utils import timezone

from activities.utils import build_tv_activity_content, hashtags_for
from fedi.audience import addressed_as
from fedi.models import FediActivity
from fedi.services.notes import (
    forget_note,
    hashtag_tags,
    note_collections,
    note_visibility,
    start_over_if_moved,
    withdraw_note,
)
from fedi.services.pieces import attach_pieces
from fedi.services.standings import publish_removal
from fedi.services.tv import (
    RATING_POST,
    REVIEW_POST,
    SHELF_STATE_TO_WIRE,
    SPELLED_OUT_SPANS,
    WATCH_STATE_FIELD,
    WATCHED_EPISODES_FIELD,
    WIRE_COMPLETE,
    WIRE_PROGRESS,
    episode_labels,
    episode_spans,
    episodes_in,
    show_of,
    tv_identity,
    tv_spoiler_label,
    tv_subject_label,
    tv_tag,
)
from fedi.utils import AP_CONTEXT, absolute_url, ap_actor, enqueue_fanout
from moviebuff.shelf_rows import CORRECTION_WINDOW, swept_up_in_a_bigger_deletion
from moviebuff.viewing_dates import Precision, on_the_wire
from moviebuff.visibility import sayable_in

from .models import TvEpisode, TvProgress, TvSeason, TvWatch, TvWatchlist, TvWatchSession
from .selectors import published_as, session_episodes
from .services.completion import finish_already_said
from .services.progress import recompute_progress, recount_around_what_was_typed
from .services.runs import taken_down, unsay_runs_about
from .services.sweeps import episodes_covered
from .services.viewings import released_episodes_under

# How each shelf standing reads as the opening verb of the sentence a peer with
# no TV support falls back to showing.
STATE_VERBS = {
    "watchlist": "Want to watch",
    "watching": "Watching",
    "watched": "Watched",
    "dropped": "Dropped",
}


def _build_attachment(url):
    """Return a single-element ActivityPub attachment list for a poster URL."""
    media_type, _ = mimetypes.guess_type(url)
    return [{"type": "Document", "mediaType": media_type or "image/jpeg", "url": url}]


def _note_id(row):
    """Ensure ``row`` has a stable note identity and return its URL."""
    if not row.fedi_review_uuid:
        row.fedi_review_uuid = uuid4()
    note_id = absolute_url(reverse("note_object", args=[row.fedi_review_uuid]))
    row.ap_object_id = note_id
    type(row).objects.filter(pk=row.pk).update(
        fedi_review_uuid=row.fedi_review_uuid, ap_object_id=note_id
    )
    return note_id


def _publish_standing(profile, *, is_watchlist) -> bool:
    """Whether a change of standing may leave this server.

    The two axes are gated by the two settings a member already has: what they
    mean to watch by ``fedi_watchlist``, what they have watched or given up on by
    ``fedi_watched``.
    """
    if not (settings.ACTIVITYPUB_ENABLED and profile and profile.fedi_enabled):
        return False
    return profile.fedi_watchlist if is_watchlist else profile.fedi_watched


def _publish_watch(profile) -> bool:
    """Whether a viewing may leave this server."""
    return bool(
        settings.ACTIVITYPUB_ENABLED
        and profile
        and profile.fedi_enabled
        and profile.fedi_rating_review
    )


def _upsert_tv_note(
    user,
    row,
    *,
    wire_state,
    verb,
    watched_date,
    publish,
    watched=(),
    watched_precision=None,
    post="",
):
    """Create or update the note that carries ``row``, and fan it out.

    ``watched_precision`` is set for a viewing and left out for a standing, which
    is a shelf rather than something seen on a day. ``post`` names a grade or
    words given to something already finished — see :func:`_said_afterwards`.
    """
    afterwards = bool(post)
    seen_that_day = watched_precision is not None and not afterwards
    actor = getattr(user, "fediactor", None)
    if not actor:
        return None
    subject = row.subject
    level = row.level
    if subject is None or level is None:
        return None

    start_over_if_moved(user, row)

    visibility = note_visibility(user, row)
    addressing = addressed_as(visibility, actor.followers_url)
    note_id = _note_id(row)
    subject_url = absolute_url(subject.get_absolute_url())
    now = timezone.now().isoformat()
    # A grade and a review are said about a viewing, so only :class:`TvWatch`
    # carries them; the two standings have no such columns to read.
    rating = getattr(row, "rating", None)
    review = getattr(row, "review", "")
    content = build_tv_activity_content(
        label=tv_subject_label(subject, level),
        url=subject_url,
        verb=verb,
        rating=rating,
        review=review,
        # The member's day, not the one UTC happens to be on: this row is often
        # read back from the database — a season redated by its last episode is
        # assigned a Max() straight off it — and .date() on that is the day before
        # for anything watched after midnight.
        # Not on a grading: the day would read as the day of the grade.
        when="" if afterwards else on_the_wire(watched_date, watched_precision or Precision.DAY),
        watched=seen_that_day,
        graded_in_sentence=afterwards and not review,
    )
    note = {
        "id": note_id,
        "type": "Note",
        "attributedTo": actor.actor_id,
        "url": note_id,
        **addressing,
        "content": content,
        "published": now,
        # AS2 §3.3 extensions: the identity a peer resolves the subject by, the
        # episodes a sitting covered, and the standing the entry records — none of
        # the three left to the prose.
        "tv": tv_identity(
            subject, level, watched, _stands_on(user, subject, level, row.visibility), post
        ),
        # The work a catalogue files the entry under, and the words the sentence
        # ends on: a hashtag is what a note declares, not what its text happens
        # to spell.
        "tag": [
            # Named for what the note is about, which is what a reader is shown.
            {**tv_tag(*_filed_under(subject, level)), "name": tv_subject_label(subject, level)},
            *hashtag_tags(hashtags_for("TV", watched=seen_that_day, rating=rating)),
        ],
        WATCH_STATE_FIELD: wire_state,
    }
    if watched_date:
        # AS2 §4.5. Localised for the same reason the day above is: the offset
        # written here is what says which day a peer is being told about.
        note["startTime"] = timezone.localtime(watched_date).isoformat()
    if rating is not None:
        note["rating"] = rating
    if review:
        note["review"] = review
        if getattr(row, "spoiler", False):
            # The content warning every Mastodon-like server folds a post under,
            # naming what it spoils — by number, never by the episode's title —
            # so a reader who has seen it can open it.
            note["summary"] = f"Spoiler: {tv_spoiler_label(subject, level)}"
            note["sensitive"] = True
    poster = show_of(subject, level).poster_url_card
    if poster:
        note["attachment"] = _build_attachment(poster)
    note.update(note_collections(row.fedi_review_uuid))

    is_update = row.activity is not None
    activity_type = "Update" if is_update else "Create"
    activity_id = absolute_url(reverse("activity", args=[uuid4()]))
    payload = {
        "@context": AP_CONTEXT,
        "id": activity_id,
        "type": activity_type,
        "actor": ap_actor(actor),
        **addressing,
        "object": note,
        "published": now,
    }
    if is_update:
        prior = row.activity.payload.get("object", {})
        note["published"] = prior.get("published", now)
        note["updated"] = now
        payload["published"] = row.activity.payload.get("published", now)
        payload["updated"] = now

    # After the times are settled and before the payload is stored, as a film's
    # note does it: a piece wears the note's own published and updated.
    attach_pieces(note, wire_state)

    if is_update:
        act = row.activity
        act.ap_id = activity_id
        act.type = activity_type
        act.payload = payload
        # Only a note still standing, for the same readers, is edited in place:
        # :func:`fedi.services.notes.start_over_if_moved` sent every other to a new one.
        act.save(update_fields=["ap_id", "type", "payload", "updated_at"])
    else:
        act = FediActivity.objects.create(
            actor=actor,
            ap_id=activity_id,
            type=activity_type,
            payload=payload,
            visibility=visibility,
            narrowed_by_limit=visibility != row.visibility,
        )
        row.activity = act
        type(row).objects.filter(pk=row.pk).update(activity=act)

    if publish:
        transaction.on_commit(lambda: enqueue_fanout(act))
    return act


def _was_just_removed(update_fields, row) -> bool:
    """Whether this save is the one that took ``row`` off its shelf.

    Keyed on the columns written, because :func:`moviebuff.shelf_rows.retract` is the only
    writer of ``removed_at`` and writes nothing else — so a later save on an
    already-removed row cannot say it a second time.
    """
    return bool(row.removed_at and update_fields and set(update_fields) == {"removed_at"})


def _item_url(row) -> str:
    """The catalogue address of what a row is about — what a ``Remove`` points at."""
    subject = row.subject
    return absolute_url(subject.get_absolute_url()) if subject is not None else ""


# --- Watchlist: the intention -----------------------------------------------


@receiver(post_save, sender=TvWatchlist)
def _watchlist_added(sender, instance, created, **kwargs):
    """Say once that a member means to watch this, and never take it back here.

    Only on creation: the row carries nothing else anybody else needs told. The
    one later save that is anybody's business is the member taking it off the
    list, which is a change of shelf and not of sentence — so it travels as a
    ``Remove`` and leaves this note exactly where it was published.
    """
    if not created:
        if _was_just_removed(kwargs.get("update_fields"), instance):
            publish_removal(
                instance.user,
                item_url=_item_url(instance),
                wire_state=SHELF_STATE_TO_WIRE["watchlist"],
                visibility=instance.visibility,
            )
        return
    profile = getattr(instance.user, "userprofile", None)
    _upsert_tv_note(
        instance.user,
        instance,
        wire_state=SHELF_STATE_TO_WIRE["watchlist"],
        verb=STATE_VERBS["watchlist"],
        watched_date=None,
        publish=_publish_standing(profile, is_watchlist=True),
    )


# --- Progress: the fact (watching / watched / dropped) ----------------------


@receiver(pre_save, sender=TvProgress)
def _store_previous_progress(sender, instance, **kwargs):
    if not instance.pk:
        instance._prev = None
        return
    try:
        instance._prev = TvProgress.objects.get(pk=instance.pk).state
    except TvProgress.DoesNotExist:
        instance._prev = None


@receiver(post_save, sender=TvProgress)
def _progress_changed(sender, instance, created, **kwargs):
    # Taking a standing back is a shelf moving, not a sentence changing: the note
    # stays, and the peers are told the subject has left the shelf it named.
    if _was_just_removed(kwargs.get("update_fields"), instance):
        if not instance.derived:
            publish_removal(
                instance.user,
                item_url=_item_url(instance),
                wire_state=SHELF_STATE_TO_WIRE.get(instance.state, ""),
                visibility=instance.visibility,
            )
        return
    prev = getattr(instance, "_prev", None)
    if not created and prev == instance.state:
        return
    # A different standing is a different sentence, so it gets a post of its own
    # and the old one stays where it was published. Rewriting would have left
    # every reply and boost collected under "Watching" hanging off a post that
    # now read "Dropped" — and it is the same row only because this table keeps
    # one row per member and subject, which is a storage fact, not something
    # anybody said. Films never had the problem: their two standings are two
    # tables, so they were always two notes.
    if prev is not None and prev != instance.state:
        forget_note(instance)
    # A standing the episodes decided is not a second statement: whoever ticked
    # them has already said it, and this row exists so that shelves need not count
    # episodes to find it out.
    if instance.derived:
        return
    # A watched standing always rides with a viewing (:class:`TvWatch`), which is
    # the note that carries it — with its date, grade and review — the way a film's
    # durable note is its ``Watched`` review, not a bare standing. Emitting a
    # standing note here as well would federate the same viewing twice, so it
    # stays silent and lets the viewing speak for it.
    if instance.state == TvProgress.WATCHED:
        return
    profile = getattr(instance.user, "userprofile", None)
    _upsert_tv_note(
        instance.user,
        instance,
        wire_state=SHELF_STATE_TO_WIRE.get(instance.state, ""),
        verb=STATE_VERBS[instance.state],
        watched_date=None,
        publish=_publish_standing(profile, is_watchlist=False),
    )


@receiver(post_delete, sender=TvWatchlist)
def _watchlist_destroyed(sender, instance, origin=None, **kwargs):
    """Take the note down with a list entry that was a slip.

    Only a destroyed row reaches here. Taking a series off a list one has really
    kept marks the row instead, which fires no receiver at all — see
    :func:`moviebuff.shelf_rows.retract`.
    """
    if swept_up_in_a_bigger_deletion(instance, origin):
        return
    withdraw_note(instance.user, getattr(instance, "activity", None), instance.ap_object_id)


@receiver(post_delete, sender=TvProgress)
def _progress_deleted(sender, instance, origin=None, **kwargs):
    if swept_up_in_a_bigger_deletion(instance, origin):
        return
    # A counted standing going away is not a retraction — nobody said it, so
    # there is nothing to unsay. Only a member clearing a standing they set
    # themselves takes the note down with it.
    if instance.derived:
        return
    withdraw_note(instance.user, getattr(instance, "activity", None), instance.ap_object_id)


# --- Watch: one viewing ------------------------------------------------------


@receiver(pre_save, sender=TvWatch)
def _store_previous_watch(sender, instance, **kwargs):
    # The date belongs here with the grade and the words: the note says when the
    # thing was watched, both in its sentence and in its startTime, so a viewing
    # moved to another day is a viewing whose note no longer tells the truth. So
    # does the spoiler box, which is the warning the note is folded under.
    # And so does who may read it: a note keeps its audience for life, so a
    # viewing whose visibility moved is one whose note is written anew.
    if not instance.pk:
        instance._prev = (None, "", None, False, None, None)
        return
    try:
        prev = TvWatch.objects.get(pk=instance.pk)
        instance._prev = (
            prev.rating,
            prev.review,
            prev.watched_date,
            prev.spoiler,
            prev.visibility,
            prev.watched_precision,
        )
    except TvWatch.DoesNotExist:
        instance._prev = (None, "", None, False, None, None)


@receiver(post_save, sender=TvWatch)
def _watch_logged(sender, instance, created, **kwargs):
    # A viewing taken back is a shelf moving, not a sentence changing: the note
    # stays published, and the peers are told the subject has left the shelf it
    # named. A viewing of the last hour never reaches here — that destroys the
    # row, and the Delete goes out through the receiver below.
    if _was_just_removed(kwargs.get("update_fields"), instance):
        publish_removal(
            instance.user,
            item_url=_item_url(instance),
            wire_state=_watch_wire_state(instance),
            visibility=instance.visibility,
        )
        return
    prev = getattr(instance, "_prev", (None, "", None, False, None, None))
    said = (
        instance.rating,
        instance.review,
        instance.watched_date,
        instance.spoiler,
        instance.visibility,
        instance.watched_precision,
    )
    spans = _episodes_named(instance)
    if not created and prev == said and spans == _spans_said(instance):
        return
    if published_as(instance) and instance.rating is None and not instance.review:
        # A rating or a review emptied of its grade and its words says nothing,
        # and rewritten it would announce the season finished a second time.
        withdraw_note(instance.user, instance.activity, instance.ap_object_id)
        forget_note(instance)
        return
    if (
        not instance.episode_id
        and instance.activity is None
        and instance.rating is None
        and not instance.review
        and _finish_told_before(instance)
    ):
        # Nothing graded and nothing written about a season whose finish was
        # told already: there is nothing new to say, and saying it would post
        # that finish a second time.
        return
    # A bare tick inside a run says nothing on its own: the run's note speaks for
    # every episode in it, which is the whole reason a run exists. Grading or
    # reviewing one, or giving it an audience of its own, takes it out of the
    # run — see :func:`tv.services.viewings.speaks_on_its_own` — and it speaks again.
    if (
        instance.session_id
        and instance.rating is None
        and not instance.review
        and instance.visibility == instance.session.visibility
    ):
        return
    if instance.episode_id:
        # The note about to be raised says where the series stands, and the
        # standing is counted from the viewings underneath — this one included,
        # and it has only just been written. Counted here rather than left to
        # whoever did the writing because the write *is* what raises the note:
        # the log form counted afterwards and the picker never counted at all,
        # so an episode reached a peer with nothing saying whether the series was
        # under way, over or given up on. See :func:`_stands_on`. A write that is
        # only filling in, as an import does, leaves a standing the member typed.
        if getattr(instance, "filling_in", False):
            recount_around_what_was_typed(instance.user, instance.episode)
        else:
            recompute_progress(instance.user, instance.episode)
    profile = getattr(instance.user, "userprofile", None)
    published = _publish_watch(profile)
    post = ""
    if _said_afterwards(instance, moved=prev[4] not in (None, instance.visibility)):
        post = REVIEW_POST if instance.review else RATING_POST
    if post:
        verb = "Reviewed" if post == REVIEW_POST else "Rated"
    elif spans:
        verb = _session_verb(instance.level, spans, episodes_in(spans), False)
    else:
        verb = "Watched"
    note = _upsert_tv_note(
        instance.user,
        instance,
        wire_state=_watch_wire_state(instance),
        verb=verb,
        watched_date=instance.watched_date,
        watched_precision=instance.watched_precision,
        publish=published,
        watched=spans,
        post=post,
    )
    _unsay_watching_said_just_now(instance, note, published=published)
    if instance.episode_id and prev[4] not in (None, instance.visibility):
        unsay_runs_about(instance)


# --- A run of episodes, and the one note it raises ---------------------------


@receiver(post_save, sender=TvWatchSession)
def _session_settled(sender, instance, created, **kwargs):
    """Raise or rewrite the one note a run of episodes carries.

    Not on creation: a run is opened before its first tick exists, so there is
    nothing to say yet. Every settle after that rewrites the same note — the same
    address, the same thread, whatever it has collected — until the window closes
    and the next tick opens a run of its own.

    There is no "has anything changed" guard, and there was one, and it was wrong:
    it compared the row against itself as the database already held it, so a run
    that had just lost an episode read the same count on both sides and the
    rewrite was skipped. A note saying "Finished Season 1" then outlived the shelf
    it came from, on every server holding it. Every caller of
    :func:`~tv.services.runs.settle_watch_session` is a deliberate moment — a tick
    added, taken back, or leaving the run — so settling is reason enough to speak.
    """
    if created or taken_down(instance):
        # Taken down by its author, it says nothing more: a later tick, or one
        # leaving, is no reason to publish it again.
        return
    subject, level = instance.subject, instance.level
    if subject is None:
        return
    episodes = session_episodes(instance)
    if not episodes:
        return
    # Which episodes, not merely how many: three evenings on one season say the
    # same thing about the season and different things about the evening.
    spans = episode_spans(episodes)
    complete = level == "episode" or _is_watched(instance.user, subject, instance.visibility)
    profile = getattr(instance.user, "userprofile", None)
    published = _publish_watch(profile)
    note = _upsert_tv_note(
        instance.user,
        instance,
        wire_state=WIRE_COMPLETE if complete else WIRE_PROGRESS,
        verb=_session_verb(level, spans, len(episodes), complete),
        watched_date=instance.last_tick_at,
        watched_precision=Precision.DAY,
        publish=published,
        watched=spans,
    )
    _unsay_watching_said_just_now(instance, note, published=published)


def restate_watch_session(session) -> bool:
    """Rewrite what a run's published note says, without changing what it said.

    Every evening published before a note carried which episodes it covered says
    the one thing a shelf state can say — that a season is under way — and so
    does every other evening spent on that season. This restates them: the
    stretches into the sentence and into the field beside it, and the ``Update``
    that carries the correction to every server holding the post.

    What the note *said* is read back off the note rather than counted afresh: a
    season finished weeks after the evening must not turn that evening's post
    into "Finished". Only the wording and the fields beside it change.

    An evening of one episode is restated too. Its sentence does not move — the
    link names the episode — but the note gains where the season it belongs to
    stands, which is what a card puts its badge beside.

    Returns whether anything was restated, so a backfill can say what it did.
    """
    activity = session.activity
    if activity is None:
        return False
    subject, level = session.subject, session.level
    if subject is None or level is None:
        return False
    episodes = session_episodes(session)
    if not episodes:
        return False
    spans = episode_spans(episodes)
    said = activity.payload.get("object", {}).get(WATCH_STATE_FIELD) or WIRE_PROGRESS
    profile = getattr(session.user, "userprofile", None)
    _upsert_tv_note(
        session.user,
        session,
        wire_state=said,
        verb=_session_verb(level, spans, len(episodes), said == WIRE_COMPLETE),
        watched_date=session.last_tick_at,
        watched_precision=Precision.DAY,
        publish=_publish_watch(profile),
        watched=spans,
    )
    return True


def _said_afterwards(viewing, *, moved=False) -> bool:
    """Whether a viewing of a season or a series grades or reviews it after the fact.

    A season finished one episode at a time already said "Finished" in the
    evening that ended it; a grade or words given to it afterwards are a rating
    or a review of it, and saying "finished" again posted the same season twice.
    Decided once, when its note is first written — by whether the standing was
    already "watched" before this viewing (``viewing.finished_before``) — and
    read back off that note at every later rewrite, so that correcting a date
    does not turn a review into a second finish, or a finish into a review.
    Nothing graded and nothing written is no rating and no review, and a season
    no longer seen whole is not finished: either way the viewing speaks as one.
    """
    if viewing.episode_id or (viewing.rating is None and not viewing.review):
        return False
    if _watch_wire_state(viewing) != WIRE_COMPLETE:
        return False
    # A note moving to another audience is written anew for it, and what was told
    # to the old one is not what the new one has read.
    said = viewing.activity.payload.get("object") if viewing.activity else None
    if isinstance(said, dict) and not moved:
        return bool(published_as(viewing))
    return _finish_told_before(viewing)


def _finish_told_before(viewing) -> bool:
    """Whether the finish of a viewing's subject had been told before this viewing was written."""
    if hasattr(viewing, "finished_before"):
        return viewing.finished_before
    # Logged with no picker: nothing was ticked, so now is as it was before.
    return finish_already_said(viewing.user, viewing.subject, viewing.visibility)


def _episodes_named(viewing) -> list[dict]:
    """The stretches a viewing of a season or a series names, when it covered only part.

    "Watched Season 3" over two of its twelve episodes would claim it finished,
    so a viewing that leaves the subject under way says which episodes it was, as
    an evening of them does. One that covered every episode out says the subject:
    a rewatch under way is not two episodes of it. A viewing saved again with no
    picker behind it, an edit of its grade or its date, keeps the episodes its
    note already named.
    """
    if viewing.episode_id or _watch_wire_state(viewing) != WIRE_PROGRESS:
        return []
    covered = episodes_covered(viewing)
    if not covered and not hasattr(viewing, "sweeping"):
        return _spans_said(viewing)
    if not covered or len(covered) >= len(released_episodes_under(viewing.subject)):
        return []
    return episode_spans(covered)


def _spans_said(row) -> list:
    """The episodes the note ``row`` published last named, as it named them."""
    if row.activity is None:
        return []
    identity = row.activity.payload.get("object", {}).get("tv") or {}
    return identity.get(WATCHED_EPISODES_FIELD, [])


def _watching_said_before(note, user, container, level):
    """The "Watching" ``user`` published about ``container`` inside the correction window,
    before ``note``.

    Read off the notes themselves rather than off the standing: a viewing that
    finishes the season has moved the standing on, and let go of its note, by the
    time its own note is written. A standing's note is the one no viewing and no
    evening carries.
    """
    carried = [
        *TvWatch.all_viewings.filter(user=user, activity__isnull=False).values_list(
            "activity", flat=True
        ),
        *TvWatchSession.objects.filter(user=user, activity__isnull=False).values_list(
            "activity", flat=True
        ),
    ]
    return (
        FediActivity.objects.filter(
            actor=note.actor,
            type__in=("Create", "Update"),
            deleted_at__isnull=True,
            created_at__gte=timezone.now() - CORRECTION_WINDOW,
            created_at__lt=note.created_at,
            **{
                f"payload__object__{WATCH_STATE_FIELD}": WIRE_PROGRESS,
                "payload__object__tv__type": level,
                "payload__object__tag__0__href": absolute_url(container.get_absolute_url()),
            },
        )
        .exclude(pk__in=carried)
        .order_by("-created_at")
        .first()
    )


def _unsay_watching_said_just_now(entry, note, *, published) -> None:
    """Withdraw the "Watching" a viewing has just overtaken, said moments before it.

    Putting a season on "Watching" and then logging what was seen of it is one
    gesture in two presses, and must not reach followers as two posts about the
    same season a few seconds apart. Inside the correction window the standing's
    note was a step on the way, and the viewing, which says more, takes its place —
    provided the viewing is news to the same readers: a record of the past reaches
    nobody's feed, and a narrower audience leaves some readers watching the post go
    with nothing in its stead. Only a note newer than the "Watching" overtakes it,
    so correcting an old viewing never takes down what was said since. The
    standing itself stays where the member put it; only its note goes.
    """
    if note is None or note.backfilled:
        return
    profile = getattr(entry.user, "userprofile", None)
    if not (published or not _publish_standing(profile, is_watchlist=False)):
        return
    container, level = _filed_under(entry.subject, entry.level)
    said = _watching_said_before(note, entry.user, container, level)
    if said is None or note.visibility not in sayable_in(said.visibility):
        return
    withdraw_note(entry.user, said, said.payload["object"]["id"])
    for standing in TvProgress.objects.filter(user=entry.user, activity=said):
        forget_note(standing)


def _session_verb(level, spans, ticks, complete) -> str:
    """How a run opens its sentence: what it did, and to which episodes.

    An episode is atomic and simply watched. A season or a series is either
    finished or as far in as the evening got — which used to be a bare count, so
    three evenings on one season published three sentences a reader could not
    tell apart. The stretches are what tell them apart, and they are said here in
    the same shape a card says them in: see
    :func:`~fedi.services.tv.episode_labels`.
    """

    if level == "episode":
        return "Watched"
    if complete:
        return "Finished"
    said = _episodes_said(spans)
    if said:
        # No "episodes" before it: the notation says so, and the link that
        # follows names the season it belongs to.
        return f"Watched {said} of"
    return f"Watched {ticks} episode{'s' if ticks != 1 else ''} of"


def _episodes_said(spans) -> str:
    """The stretches a run covered, in the notation every surface writes them in.

    Not translated and not spelled out: "S03E06–E07" is the same in every
    language the site speaks, and it is what a card says a line above the same
    numbers. See :func:`~fedi.services.tv.episode_labels`.
    """
    if not spans or len(spans) > SPELLED_OUT_SPANS:
        return ""
    return ", ".join(
        label["first"] if label["shape"] == "one" else f"{label['first']}–{label['last']}"
        for label in episode_labels(spans)
    )


def _stands_on(user, subject, level, visibility) -> str:
    """Where the season or series holding an episode stands for this member.

    An episode is atomic — the note existing says it was watched — so its own
    standing tells a card nothing. What a card puts a badge beside is the series
    name, at every level, so what the badge needs is how the series is going —
    as far as everyone the note reaches may read it.

    The season first and the series behind it: somebody five episodes into
    season three has a standing on that season, and one who marked the whole
    series without ever touching a season has it a level up. Nothing at all is
    an honest answer, and leaves the note saying only what it says about its
    episode.
    """
    if level != "episode":
        return ""
    season = subject.season
    kept_back = False
    for container, field in ((season, "season"), (season.show, "show")):
        held = (
            TvProgress.objects.live()
            .filter(user=user, **{field: container})
            .values_list("state", "visibility")
            .first()
        )
        if held is None:
            continue
        state, kept_for = held
        if kept_for in sayable_in(visibility):
            return SHELF_STATE_TO_WIRE.get(state, "")
        kept_back = True
    # A standing kept from these readers still stands, and saying nothing reads
    # as an episode that finished the series — the one thing it may not say. The
    # episode they may read tells them the series is under way, and no more.
    return SHELF_STATE_TO_WIRE[TvProgress.WATCHING] if kept_back else ""


def _filed_under(subject, level):
    """The work and level a catalogue files an entry under: an episode's season."""
    if level == "episode":
        return subject.season, "season"
    return subject, level


def _is_watched(user, container, visibility=None) -> bool:
    """Whether the member's standing on this container says they have finished it.

    Asked for a note addressed ``visibility``, only a standing everyone it
    reaches may read counts: an evening in public must not tell that a season
    was finished when one of its episodes was kept to its author.
    """
    field = "season" if isinstance(container, TvSeason) else "show"
    standings = TvProgress.objects.live().filter(
        user=user, state=TvProgress.WATCHED, **{field: container}
    )
    if visibility is not None:
        standings = standings.filter(visibility__in=sayable_in(visibility))
    return standings.exists()


def _watch_wire_state(watch):
    """What a viewing says on the wire: finished, or as far as they have got.

    An episode is atomic — seen or not — so it always travels as finished. A
    season or a series travels as whatever the count underneath it says, so that
    marking a run still coming out reads to a peer the way it reads here: up to
    date, not over. The standing is written before the viewing for this reason,
    and read whoever it is for: a season marked watched is the member saying so
    themselves, to whoever they chose.
    """
    subject = watch.subject
    if subject is None or isinstance(subject, TvEpisode):
        return WIRE_COMPLETE
    return WIRE_COMPLETE if _is_watched(watch.user, subject) else WIRE_PROGRESS


@receiver(post_delete, sender=TvWatch)
def _watch_deleted(sender, instance, origin=None, **kwargs):
    if swept_up_in_a_bigger_deletion(instance, origin):
        return
    withdraw_note(instance.user, getattr(instance, "activity", None), instance.ap_object_id)
    if instance.session_id:
        # The run said "Finished Season 1" to everybody holding it. Taking one of
        # its episodes back has to reach that sentence, or the note and the shelf
        # it came from disagree for good.
        from .services.runs import resettle_after_a_tick_went

        session_id, episode_id = instance.session_id, instance.episode_id
        transaction.on_commit(lambda: resettle_after_a_tick_went(session_id, episode_id))
    elif instance.episode_id:
        from .services.runs import withdraw_run_emptied_by

        transaction.on_commit(lambda: withdraw_run_emptied_by(instance))
