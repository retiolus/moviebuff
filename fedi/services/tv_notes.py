"""What a series entry says on the wire: a viewing, a run of episodes, a standing, a wish.

Only the series' own part; the rest is :mod:`fedi.services.entry_notes`'s.
"""

from __future__ import annotations

from django.utils import timezone, translation
from django.utils.functional import Promise

from activities.utils import build_tv_activity_content, hashtags_for, spoiler_warning
from fedi.services.entry_notes import poster_attachment
from fedi.services.languages import labelled
from fedi.services.markup import hashtag_tags, with_words, written
from fedi.services.movies import start_time_precision
from fedi.services.tv import (
    WATCH_STATE_FIELD,
    show_of,
    tv_identity,
    tv_spoiler_label,
    tv_subject_label,
    tv_tag,
)
from fedi.utils import absolute_url
from moviebuff.languages import sentence_language
from moviebuff.time_zones import zone_named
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
    verb: str | Promise,
    watched_date,
    watched=(),
    watched_precision=None,
    watched_zone: str = "",
    post: str = "",
    stands: str = "",
    mentions: bool = False,
) -> dict:
    """What ``row`` says about its subject, in the note that carries it.

    ``watched_precision`` is set for a viewing, not a standing, ``watched_zone`` when it was dated
    elsewhere than where days are counted now; ``mentions`` links the accounts its words name.
    """
    zone = zone_named(watched_zone) or timezone.get_current_timezone()
    day = timezone.localdate(watched_date, zone) if watched_date else None
    afterwards = bool(post)
    seen_that_day = watched_precision is not None and not afterwards
    subject, level = row.subject, row.level
    # A grade and a review are said about a viewing, so only a viewing carries them; the two
    # standings have no such columns to read.
    rating = getattr(row, "rating", None)
    review = getattr(row, "review", "")
    language = getattr(row, "language", "") if review else ""
    words = written(review, mentions=mentions, author=getattr(row.user, "fediactor", None))
    # ``verb`` is lazy, so it is spelled here, in the review's language.
    with translation.override(sentence_language(language)):
        # The day it was dated to there, not UTC's. Not on a grading.
        when = "" if afterwards else on_the_wire(day, watched_precision or Precision.DAY)
        content = build_tv_activity_content(
            label=tv_subject_label(subject, level),
            url=absolute_url(subject.get_absolute_url()),
            verb=verb,
            rating=rating,
            review_html=words.html,
            when=when,
            watched=seen_that_day,
            graded_in_sentence=afterwards and not review,
        )
        # Named by number, never by the episode's title.
        warning = (
            spoiler_warning(tv_spoiler_label(subject, level))
            if review and getattr(row, "spoiler", False)
            else ""
        )
    body = {
        "content": content,
        **labelled(content, language),
        # AS2 §3.3 extensions: the identity a peer resolves the subject by, the episodes a
        # sitting covered, and the standing the entry records.
        "tv": tv_identity(subject, level, watched, stands, post),
        # The work a catalogue files the entry under, and the sentence's hashtags: declared,
        # not spelled in the text.
        "tag": [
            # Named for what the note is about, which is what a reader is shown.
            {**tv_tag(*filed_under(subject, level)), "name": tv_subject_label(subject, level)},
            *with_words(
                hashtag_tags(hashtags_for("TV", watched=seen_that_day, rating=rating)), words
            ),
        ],
        WATCH_STATE_FIELD: wire_state,
    }
    if watched_date:
        # AS2 §4.5. Localised for the same reason the day above is: the offset written here is
        # what says which day a peer is being told about.
        body["startTime"] = timezone.localtime(watched_date, zone).isoformat()
        body.update(start_time_precision(watched_precision))
    if rating is not None:
        body["rating"] = rating
    if review:
        body["review"] = review
        if warning:
            body["summary"] = warning
            body["sensitive"] = True
    show = show_of(subject, level)
    if show.poster_url_card:
        # The series' poster at every level, so named after the series, never a spoiled episode.
        body["attachment"] = poster_attachment(show.poster_url_card, f"Poster: {show.title}")
    return body
