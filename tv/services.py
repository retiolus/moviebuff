"""Writes that keep the TV catalogue's identity converging."""

from __future__ import annotations

from .models import CANONICAL_PROVIDERS, TvEpisode, TvExternalId, TvSeason, TvShow

_SUBJECT_FIELDS = {TvShow: "show", TvSeason: "season", TvEpisode: "episode"}


def remember_external_id(subject, provider, value):
    """Record that ``provider``/``value`` names ``subject``, idempotently.

    The convergence :func:`~fedi.services.movies.remember_alias` does for movies:
    an id seen once is filed against the subject it named, so it resolves next
    time without asking. The first binding wins — a later call offering the same
    ``(provider, value)`` for a different subject returns the existing row
    unchanged, since ``(provider, value)`` is what an id names one thing means.

    The canonical anchors are refused here: they belong on the row's own unique
    column, never on the secondary table, and the resolver reads them only there.
    """
    if not provider or value in (None, ""):
        return None
    if provider in CANONICAL_PROVIDERS:
        raise ValueError(f"{provider!r} is a canonical anchor, not a secondary id")
    try:
        field = _SUBJECT_FIELDS[type(subject)]
    except KeyError as exc:
        raise TypeError(f"{subject!r} is not a TV subject") from exc
    external, _ = TvExternalId.objects.get_or_create(
        provider=provider,
        value=str(value),
        defaults={field: subject},
    )
    return external
