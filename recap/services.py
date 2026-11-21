"""Making, remaking and taking back a member's recap of a year."""

from __future__ import annotations

import datetime
import secrets

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.translation import gettext as _

from fedi.services.recap_notes import write_recap_note
from moviebuff.viewing_dates import EARLIEST_YEAR
from moviebuff.year_facts import gather, snapshot
from moviebuff.year_review import FEWEST_VIEWINGS

from .models import BannerDismissal, Recap
from .tasks import draw_card


def opens_on(year: int) -> datetime.date:
    """The day a year's recap can first be made: once the year is over."""
    return datetime.date(year + 1, 1, 1)


def closes_on(year: int) -> datetime.date:
    """The last day a year's recap can be made again with what was added since.

    January leaves time to log the films seen over the holidays.
    """
    return datetime.date(year + 1, 1, 31)


def known_year(year: int, today: datetime.date) -> bool:
    """Whether ``year`` is one anything could have been watched in, up to this one."""
    return EARLIEST_YEAR < year <= today.year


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
    if recap is None:
        # Two first clicks at once both find nothing to lock: the second insert
        # waits on the first and then fails the uniqueness, so it is told so.
        recap = Recap(user=user, year=year, key=new_key())
    recap.audience = audience
    facts = gather(user, year, recap.visible)
    if len(facts.read.films) + len(facts.read.episodes) < FEWEST_VIEWINGS:
        raise ValidationError(_("Too little was dated in this year to make a recap of it."))
    recap.facts = snapshot(facts)
    recap.made_at = timezone.now()
    # The picture of facts no longer kept must not outlive them: it may show what
    # the new audience leaves out. The task queued below draws the new one.
    recap.card = None
    recap.card_drawn_at = None
    recap.full_clean(validate_unique=False)
    try:
        with transaction.atomic():
            recap.save()
    except IntegrityError as error:
        raise ValidationError(_("This recap is already being made.")) from error
    made_at = recap.made_at.isoformat()
    transaction.on_commit(lambda: draw_card.delay(recap.pk, made_at))
    return recap


def revoke_recap(*, user, year: int) -> bool:
    """Take a recap back: its link stops working. Whether there was one."""
    deleted, _rows = Recap.objects.filter(user=user, year=year).delete()
    return bool(deleted)


def publish_recap(*, user, year: int, text: str, visibility: str, link: str):
    """Post the recap's link from the member's account, worded as they wrote it."""
    if not Recap.objects.filter(user=user, year=year).exists():
        raise ValidationError(_("Make the recap before posting it."))
    return write_recap_note(owner=user, text=text, link=link, visibility=visibility)


def dismiss_banner(*, user, year: int) -> None:
    """Remember that ``user`` closed the banner announcing their recap of ``year``."""
    # Two closings crossing each other, a form sent twice: the second is a no-op.
    BannerDismissal.objects.bulk_create(
        [BannerDismissal(user=user, year=year)], ignore_conflicts=True
    )
