"""Making, remaking and taking back a member's recap of a year."""

from __future__ import annotations

import datetime
import secrets

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext as _

from moviebuff.year_facts import gather, snapshot

from .models import Recap
from .tasks import draw_card

# How few dated viewings a year can hold and still make a recap worth a link.
FEWEST_VIEWINGS = 5


def opens_on(year: int) -> datetime.date:
    """The day a year's recap can first be made: once the year is over."""
    return datetime.date(year + 1, 1, 1)


def closes_on(year: int) -> datetime.date:
    """The last day a year's recap can be made again with what was added since.

    January leaves time to log the films seen over the holidays.
    """
    return datetime.date(year + 1, 1, 31)


def can_make(year: int, today: datetime.date) -> bool:
    return today >= opens_on(year)


def can_remake(year: int, today: datetime.date) -> bool:
    return opens_on(year) <= today <= closes_on(year)


def new_key() -> str:
    # Never all digits, so the address cannot be read as a year.
    while True:
        key = secrets.token_urlsafe(12)
        if not key.isdigit():
            return key


@transaction.atomic
def make_recap(*, user, year: int, audience: str, today: datetime.date | None = None) -> Recap:
    """Make the recap of ``year``, or make it again, keeping its key.

    Raises :class:`ValidationError` before the year is over, once a recap made
    is past its last day, and when the year holds too little to show.
    """
    today = today or timezone.localdate()
    if not can_make(year, today):
        raise ValidationError(_("A year's recap can be made once the year is over."))
    recap = Recap.objects.select_for_update().filter(user=user, year=year).first()
    if recap is not None and not can_remake(year, today):
        raise ValidationError(_("This recap is final and can no longer change."))
    recap = recap or Recap(user=user, year=year, key=new_key())
    recap.audience = audience
    facts = gather(user, year, recap.visible)
    if len(facts.read.films) + len(facts.read.episodes) < FEWEST_VIEWINGS:
        raise ValidationError(_("Too little was dated in this year to make a recap of it."))
    recap.facts = snapshot(facts)
    recap.made_at = timezone.now()
    recap.full_clean()
    recap.save()
    made_at = recap.made_at.isoformat()
    transaction.on_commit(lambda: draw_card.delay(recap.pk, made_at))
    return recap


def revoke_recap(*, user, year: int) -> bool:
    """Take a recap back: its link stops working. Whether there was one."""
    deleted, _rows = Recap.objects.filter(user=user, year=year).delete()
    return bool(deleted)
