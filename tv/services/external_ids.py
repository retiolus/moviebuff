from __future__ import annotations

from django.db import IntegrityError, transaction

from moviebuff.catalogues import SOURCE_PEER, outranks

from ..models import CANONICAL_PROVIDERS, TvExternalId, subject_field


def remember_external_id(subject, provider, value, *, source=SOURCE_PEER):
    """Record that ``provider``/``value`` names ``subject``, idempotently.

    The better-placed ``source`` wins (:func:`moviebuff.catalogues.outranks`); no merging.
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
        # Another writer filed the same id between the read and the insert; the savepoint keeps the
        # transaction usable.
        external = TvExternalId.objects.filter(provider=provider, value=value).first()
        if external is None:
            raise
        return _settle_external_id(external, subject, source)


def _contradicts_a_better_source(subject, provider, value, source):
    """Say whether this subject is already given a different id there, on better word.

    Read at the level the claim is about: a season and its series may carry different ids.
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
        # The same pairing said again: hold it on the better source, so a disagreement has more to
        # beat.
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
