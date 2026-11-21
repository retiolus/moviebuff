"""What a series entry says on the wire: a viewing, a run of episodes, a standing, a wish.

Only the series' own part of the note, from what :mod:`tv.services.publishing` has
decided it says. Its address, audience, verb and delivery are
:mod:`fedi.services.entry_notes`'s, the same for a film.
"""

from __future__ import annotations

from django.utils import timezone

from activities.utils import build_tv_activity_content, hashtags_for
from fedi.services.entry_notes import poster_attachment
from fedi.services.notes import hashtag_tags
from fedi.services.tv import (
    WATCH_STATE_FIELD,
    show_of,
    tv_identity,
    tv_spoiler_label,
    tv_subject_label,
    tv_tag,
)
from fedi.utils import absolute_url
from moviebuff.viewing_dates import Precision, on_the_wire


def filed_under(subject, level):
    """The work and level a catalogue files an entry under: an episode's season."""
    if level == "episode":
        return subject.season, "season"
    return subject, level


def tv_body(
    row,
    *,
    wire_state: str,
    verb: str,
    watched_date,
    watched=(),
    watched_precision=None,
    post: str = "",
    stands: str = "",
) -> dict:
    """What ``row`` says about its subject, in the note that carries it.

    ``watched_precision`` is set for a viewing and left out for a standing, which
    is a shelf rather than something seen on a day. ``post`` names a grade or
    words given to something already finished; ``stands`` is where the series an
    episode belongs to stands, as far as the note's readers may know.
    """
    afterwards = bool(post)
    seen_that_day = watched_precision is not None and not afterwards
    subject, level = row.subject, row.level
    # A grade and a review are said about a viewing, so only a viewing carries
    # them; the two standings have no such columns to read.
    rating = getattr(row, "rating", None)
    review = getattr(row, "review", "")
    content = build_tv_activity_content(
        label=tv_subject_label(subject, level),
        url=absolute_url(subject.get_absolute_url()),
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
    body = {
        "content": content,
        # AS2 §3.3 extensions: the identity a peer resolves the subject by, the
        # episodes a sitting covered, and the standing the entry records — none of
        # the three left to the prose.
        "tv": tv_identity(subject, level, watched, stands, post),
        # The work a catalogue files the entry under, and the words the sentence
        # ends on: a hashtag is what a note declares, not what its text happens
        # to spell.
        "tag": [
            # Named for what the note is about, which is what a reader is shown.
            {**tv_tag(*filed_under(subject, level)), "name": tv_subject_label(subject, level)},
            *hashtag_tags(hashtags_for("TV", watched=seen_that_day, rating=rating)),
        ],
        WATCH_STATE_FIELD: wire_state,
    }
    if watched_date:
        # AS2 §4.5. Localised for the same reason the day above is: the offset
        # written here is what says which day a peer is being told about.
        body["startTime"] = timezone.localtime(watched_date).isoformat()
    if rating is not None:
        body["rating"] = rating
    if review:
        body["review"] = review
        if getattr(row, "spoiler", False):
            # The content warning every Mastodon-like server folds a post under,
            # naming what it spoils — by number, never by the episode's title —
            # so a reader who has seen it can open it.
            body["summary"] = f"Spoiler: {tv_spoiler_label(subject, level)}"
            body["sensitive"] = True
    poster = show_of(subject, level).poster_url_card
    if poster:
        body["attachment"] = poster_attachment(poster)
    return body
