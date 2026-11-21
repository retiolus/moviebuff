from __future__ import annotations

from django.db import IntegrityError, transaction

from moviebuff.catalogues import SOURCE_PEER, outranks

from ..models import CANONICAL_PROVIDERS, TvExternalId, subject_field


def remember_external_id(subject, provider, value, *, source=SOURCE_PEER):
    """Record that ``provider``/``value`` names ``subject``, idempotently.

    The convergence :func:`~fedi.services.movies.remember_alias` does for movies:
    an id seen once is filed against the subject it named, so it resolves next
    time without asking.

    An id names one thing, so the pairing is exclusive and a disagreement has to
    be settled rather than averaged. ``source`` says where this one came from, and
    the better-placed source wins — see :func:`moviebuff.catalogues.outranks`.
    Equal standing leaves what is recorded alone. A repointed id merges nothing:
    a source wrong about which subject an id names has shown itself wrong, not
    shown the two subjects to be one.

    The canonical anchors are refused here: they belong on the row's own unique
    column, never on the secondary table, and the resolver reads them only there.
    """
    if not provider or value in (None, ""):
        return None
    if provider in CANONICAL_PROVIDERS:
        raise ValueError(f"{provider!r} is a canonical anchor, not a secondary id")
    value = str(value)
    if _contradicts_a_better_source(subject, provider, value, source):
        return None
    external = TvExternalId.objects.filter(provider=provider, value=value).first()
    if external is not None:
        return _settle_external_id(external, subject, source)
    try:
        with transaction.atomic():
            return TvExternalId.objects.create(
                provider=provider,
                value=value,
                source=source,
                **{subject_field(subject): subject},
            )
    except IntegrityError:
        # Another writer filed the same id between the read and the insert. The
        # savepoint is what leaves the surrounding transaction usable.
        external = TvExternalId.objects.filter(provider=provider, value=value).first()
        if external is None:
            raise
        return _settle_external_id(external, subject, source)


def _contradicts_a_better_source(subject, provider, value, source):
    """Say whether this subject is already given a different id there, on better word.

    The movie side's rule — see :func:`movies.services._contradicts_a_better_source`
    — read at the level the claim is about. A season may carry a MyAnimeList
    number while its series carries another, which is the normal shape of an
    anime, so the two never contradict each other.
    """
    held = (
        TvExternalId.objects.filter(provider=provider, **{subject_field(subject): subject})
        .exclude(value=value)
        .first()
    )
    return held is not None and outranks(held.source, source)


def _settle_external_id(external, subject, source):
    """Apply the precedence rule to an id already paired with a subject."""
    field = subject_field(subject)
    if external.level == field and getattr(external, f"{field}_id") == subject.pk:
        # The same pairing said again. Hold it on the better source, so the next
        # writer to disagree has more to beat.
        if outranks(source, external.source):
            external.source = source
            external.save(update_fields=["source"])
        return external
    if not outranks(source, external.source):
        return external
    # Exactly one of the three may be set, so the other two go as this one lands.
    for level in ("show", "season", "episode"):
        setattr(external, f"{level}_id", subject.pk if level == field else None)
    external.source = source
    external.save(update_fields=["show", "season", "episode", "source"])
    return external
