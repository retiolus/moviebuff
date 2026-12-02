"""Whether a post is about a film or a series, on its own or through its thread.

Decided once per row as stored, then carried down to answers already held.
"""

from __future__ import annotations

from fedi.services.pieces import catalogue_tag
from fedi.services.tv import is_tv_note

# The verbs that carry a post. A Delete names the same note under the same key and is not the
# post it took down.
CARRIES_A_POST = ("Create", "Update")

# Depth an arrival is carried: only there to end a cycle of addresses, which no honest peer
# mints.
SPREAD_MAX_DEPTH = 20


def names_a_title(obj: dict) -> bool:
    """Whether a note names a film or a series itself.

    In its ``tag`` as catalogues write it, or the ``movie``/``tv`` extensions of an older note.
    """
    return bool(catalogue_tag(obj)) or isinstance(obj.get("movie"), dict) or is_tv_note(obj)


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
