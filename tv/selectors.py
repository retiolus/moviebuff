"""Read queries over the TV catalogue, identity and tracking."""

from __future__ import annotations

from dataclasses import dataclass

from .models import (
    PROVIDER_TMDB,
    PROVIDER_TMDB_EPISODE,
    TMDB_AIRED,
    TvEpisode,
    TvExternalId,
    TvShow,
    TvSourceNumbering,
)


@dataclass(frozen=True)
class Positional:
    """A subject named only by its place in a source's numbering.

    The last resort, when no external id pins the subject down: which show, in
    which scheme, at which season and episode number.
    """

    show: TvShow
    ordering_scheme: str
    season_number: int
    episode_number: int


def resolve_subject(provider=None, value=None, *, positional=None):
    """Return the canonical TV subject an external reference names, or ``None``.

    Certainty first: an external id resolves an exact object, so it is tried
    before a mere position in a numbering a source is free to renumber. The
    canonical TMDB anchors are matched on the rows themselves; every other id is
    read from :class:`~tv.models.TvExternalId`. Only when no id resolves does
    ``positional`` fall back to matching a source's own numbers, and then the
    canonical numbers.

    Pure database work: it never reaches the network. A caller that first has to
    fetch and ingest an unknown subject does that off the request cycle, on
    Celery, and calls this once the rows exist.
    """
    subject = _from_external_id(provider, value)
    if subject is not None:
        return subject
    if positional is not None:
        return _from_positional(positional)
    return None


def _from_external_id(provider, value):
    if not provider or value in (None, ""):
        return None
    value = str(value)
    if provider == PROVIDER_TMDB:
        return _by_int(TvShow.objects, "tmdb_id", value)
    if provider == PROVIDER_TMDB_EPISODE:
        return _by_int(TvEpisode.objects, "tmdb_episode_id", value)
    external = (
        TvExternalId.objects.filter(provider=provider, value=value)
        .select_related("show", "season", "episode")
        .first()
    )
    return external.subject if external is not None else None


def _by_int(manager, field, value):
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return manager.filter(**{field: number}).first()


def _from_positional(positional):
    # The last resort, and the only path without a uniqueness guard behind it: a
    # source is trusted to number each episode at most once per scheme, so a slot
    # names one canonical episode. ``.first()`` under the model's ordering is a
    # deterministic tie-break should a future writer ever break that assumption;
    # the enforcing constraint belongs with that writer, not this read.
    match = (
        TvSourceNumbering.objects.filter(
            episode__season__show=positional.show,
            ordering_scheme=positional.ordering_scheme,
            season_number=positional.season_number,
            episode_number=positional.episode_number,
        )
        .select_related("episode")
        .first()
    )
    if match is not None:
        return match.episode
    # The canonical scheme carries no numbering row: its numbers are the episode's
    # own, so fall through to them rather than expecting a redundant projection.
    if positional.ordering_scheme == TMDB_AIRED:
        return TvEpisode.objects.filter(
            season__show=positional.show,
            season__season_number=positional.season_number,
            episode_number=positional.episode_number,
        ).first()
    return None
