"""Whether a post is about a film or a series, on its own or through its thread.

Decided once per row as stored, then carried down to answers already held.
"""

from __future__ import annotations

from fedi.services.pieces import as_int, catalogue_tag, list_envelope_in
from fedi.services.recap_pieces import recap_in
from fedi.services.tv import is_tv_note

# The verbs that carry a post. A Delete names the same note under the same key and is not the
# post it took down.
CARRIES_A_POST = ("Create", "Update")

# Depth an arrival is carried: only there to end a cycle of addresses, which no honest peer
# mints.
SPREAD_MAX_DEPTH = 20


def names_a_title(obj: dict) -> bool:
    """Whether a note names a film or a series itself, or shares a recap of them.

    Its ``tag`` as catalogues write it, an older note's ``movie``/``tv`` extensions, or ``recap``.
    """
    return (
        bool(catalogue_tag(obj))
        or isinstance(obj.get("movie"), dict)
        or is_tv_note(obj)
        or bool(recap_in(obj))
    )


def may_name_a_title(obj: dict) -> bool:
    """Whether a note can be about a title once kept: a list's titles are read after it is."""
    return names_a_title(obj) or bool(list_envelope_in(obj))


def lists_a_title(row, obj: dict) -> bool:
    """Whether the list a stored post carries holds a film or a series.

    Ours by the count it went out with; a peer's by its titles as read here, never by its word.
    """
    envelope = list_envelope_in(obj)
    if not envelope:
        return False
    from fedi.models import FediActivity, FediRemoteListItem

    if isinstance(row, FediActivity):
        return (as_int(envelope.get("totalItems")) or 0) > 0
    return (
        FediRemoteListItem.objects.filter(
            list__remote_actor_id=row.remote_actor_id, list__note_id=row.object_id
        )
        .exclude(movie=None, show=None)
        .exists()
    )


def settle_list_topic(remote_list) -> None:
    """Settle again the posts carrying a peer's list, once its titles were read."""
    from fedi.models import FediRemoteActivity, carry_topic_down, settle_topic

    for row in FediRemoteActivity.objects.filter(
        remote_actor_id=remote_list.remote_actor_id, object_id=remote_list.note_id
    ):
        was_about = row.about_a_title
        settle_topic(row, row.payload.get("object"))
        if row.about_a_title != was_about:
            FediRemoteActivity.objects.filter(pk=row.pk).update(about_a_title=row.about_a_title)
            carry_topic_down(row, was_about)


def thread_topic(note_id: str) -> tuple[bool, int | None, int | None]:
    """Whether the post at that address, held here, is about a title, itself or up its thread; and
    the ``(movie, show)`` it is filed under.

    A post not held reads as about none; its answers' topic is learnt on arrival.
    """
    about, movie, show = False, None, None
    if not note_id:
        return about, movie, show
    for posts in _posts_up_to(note_id):
        for is_about, movie_id, show_id in posts.values_list(
            "about_a_title", "movie_id", "show_id"
        ):
            about = about or is_about
            if movie is None and show is None:
                movie, show = movie_id, show_id
    return about, movie, show


def _posts_up_to(note_id: str):
    """The posts held here at that address, or at the top of the thread it is a line of."""
    from fedi.models import FediActivity, FediRemoteActivity, FediReply

    # A line in a thread is held under the post the whole thread hangs from, and it is that
    # post the conversation is about.
    posts = {
        note_id,
        *FediReply.objects.filter(ap_id=note_id, deleted_at__isnull=True).values_list(
            "parent_note_id", flat=True
        ),
    }
    return (
        FediRemoteActivity.objects.filter(object_id__in=posts, type__in=CARRIES_A_POST),
        FediActivity.objects.filter(
            object_id__in=posts, type__in=CARRIES_A_POST, deleted_at__isnull=True
        ),
    )


def spread_to_answers(note_id: str, *, movie_id=None, show_id=None) -> int:
    """Mark every answer held here under that post as about a title, however deep, and file the
    unfiled ones under the post's title.

    Called when a post about a title is stored: its answers were decided before it was here.
    """
    title = {"movie_id": movie_id, "show_id": show_id} if movie_id or show_id else None
    from fedi.models import FediActivity, FediRemoteActivity, FediReply

    marked = 0
    seen: set[str] = set()
    frontier = {note_id} if note_id else set()
    for _ in range(SPREAD_MAX_DEPTH):
        if not frontier:
            break
        seen |= frontier
        # An answer to one of the thread lines under these posts hangs from them just the same.
        answered = frontier | set(
            FediReply.objects.filter(parent_note_id__in=frontier).values_list("ap_id", flat=True)
        )
        found: set[str] = set()
        for model in (FediRemoteActivity, FediActivity):
            rows = model.objects.filter(answers__in=answered)
            if title is not None:
                # Filed down the whole thread, so an answer is kept from whoever its post is.
                found |= set(rows.filter(movie=None, show=None).values_list("object_id", flat=True))
                rows.filter(movie=None, show=None).update(**title)
            unmarked = rows.filter(about_a_title=False)
            found |= set(unmarked.values_list("object_id", flat=True))
            marked += unmarked.update(about_a_title=True)
        frontier = found - seen
    return marked
