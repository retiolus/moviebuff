"""Making, remaking and taking back a member's recap of a year."""

from __future__ import annotations

import datetime
import secrets

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.translation import gettext as _

from fedi.services.recap_notes import Picture, write_recap_note
from fedi.services.recap_pieces import PICTURES_MOST
from fedi.utils import absolute_url
from moviebuff.time_zones import counting_days_for
from moviebuff.viewing_dates import EARLIEST_YEAR
from moviebuff.year_facts import gather, revive, snapshot
from moviebuff.year_page import draw
from moviebuff.year_review import FEWEST_VIEWINGS
from users.models import language_of

from . import card, stories, tasks
from .descriptions import descriptions
from .models import POST, BannerDismissal, Recap, RecapPicture
from .selectors import picture_files


def opens_on(year: int) -> datetime.date:
    """The day a year's recap can first be made: once the year is over."""
    return datetime.date(year + 1, 1, 1)


def closes_on(year: int) -> datetime.date:
    """The last day a year's recap can be made again, leaving January for the holidays' films."""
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
def make_recap(
    *,
    user,
    year: int,
    audience: str,
    today: datetime.date | None = None,
    language: str = "",
) -> Recap:
    """Make the recap of ``year``, or make it again, keeping its key unless it now counts more.

    Raises :class:`ValidationError` too early, past its last day, or when the year holds too little.
    """
    today = today or timezone.localdate()
    if not can_make(year, today):
        raise ValidationError(_("A year's recap can be made once the year is over."))
    recap = Recap.objects.select_for_update().filter(user=user, year=year).first()
    if recap is not None and not can_remake(year, today):
        raise ValidationError(_("This recap is final and can no longer change."))
    if recap is None:
        # Two first clicks at once: the second insert fails the uniqueness and is told so.
        recap = Recap(user=user, year=year, key=new_key())
    elif _widens(recap.audience, audience):
        # The link already handed out, or posted, was for fewer entries.
        recap.key = new_key()
    recap.audience = audience
    facts = snapshot(gather(user, year, recap.visible))
    # Counted as a reader finds it: sensitive titles are left out of it.
    shown = revive(facts).read
    if len(shown.films) + len(shown.episodes) < FEWEST_VIEWINGS:
        raise ValidationError(_("Too few titles for a recap of these entries."))
    recap.facts = facts
    recap.made_at = timezone.now()
    # The old pictures may show what the new audience leaves out; the task below draws new ones.
    recap.card = None
    recap.card_drawn_at = None
    recap.full_clean(validate_unique=False)
    try:
        with transaction.atomic():
            recap.save()
    except IntegrityError as error:
        raise ValidationError(_("This recap is already being made.")) from error
    RecapPicture.objects.filter(recap=recap).delete()
    made_at = recap.made_at.isoformat()
    transaction.on_commit(lambda: tasks.draw_card.delay(recap.pk, made_at, language))
    return recap


@transaction.atomic
def keep_pictures(*, recap_id: int, made_at, card: bytes, stories: list[tuple[str, bytes]]) -> bool:
    """Keep what was drawn of the recap made at ``made_at``; whether it is still that recap."""
    # Two drawings of the same facts finish one after the other.
    current = Recap.objects.select_for_update().filter(pk=recap_id, made_at=made_at)
    if current.only("pk").first() is None:
        return False
    current.update(card=card, card_drawn_at=timezone.now())
    RecapPicture.objects.filter(recap_id=recap_id).delete()
    RecapPicture.objects.bulk_create(
        RecapPicture(recap_id=recap_id, moment=moment, png=png) for moment, png in stories
    )
    return True


def _widens(before: str, after: str) -> bool:
    audiences = Recap.Audience.values
    return audiences.index(after) > audiences.index(before)


def revoke_recap(*, user, year: int) -> bool:
    """Take a recap back: its link stops working. Whether there was one."""
    deleted, _rows = Recap.objects.filter(user=user, year=year).delete()
    return bool(deleted)


def publish_recap(
    *,
    user,
    year: int,
    text: str,
    visibility: str,
    link: str,
    pictures: list[str] | tuple[str, ...] = (),
    language: str = "",
):
    """Post the recap's link from the member's account, worded as they wrote it, with ``pictures``.

    Never to more readers than the entries it counts were kept for.
    """
    recap = Recap.objects.select_related("user").filter(user=user, year=year).defer("card").first()
    if recap is None:
        raise ValidationError(_("Make the recap before posting it."))
    if visibility not in recap.post_visibilities:
        raise ValidationError(_("Choose who sees the post again."))
    return write_recap_note(
        owner=user,
        text=text,
        link=link,
        year=year,
        visibility=visibility,
        pictures=_attached(recap, list(pictures), language) if pictures else (),
    )


def _attached(recap: Recap, moments: list[str], language: str) -> tuple[Picture, ...]:
    """The pictures ``moments`` name, in reading order, each described in ``language``."""
    if len(moments) > PICTURES_MOST:
        raise ValidationError(_("Tick %(most)s pictures at most.") % {"most": PICTURES_MOST})
    held = [moment for moment, _name in picture_files(recap)] if recap.card_drawn_at else []
    if not set(moments) <= set(held):
        raise ValidationError(_("The pictures were drawn again: tick them again."))
    ordered = [moment for moment in held if moment in moments]
    with (
        translation.override(language or language_of(recap.user)),
        counting_days_for(recap.user),
    ):
        said = descriptions(recap.user.username, draw(revive(recap.facts)), ordered)
    return tuple(
        Picture(
            url=absolute_url(
                recap.get_card_url()
                if moment == POST
                else reverse("recap_story", args=[recap.key, moment])
            ),
            description=said[moment],
            width=card.WIDTH if moment == POST else stories.WIDTH,
            height=card.HEIGHT if moment == POST else stories.HEIGHT,
        )
        for moment in ordered
    )


def dismiss_banner(*, user, year: int) -> None:
    """Remember that ``user`` closed the banner announcing their recap of ``year``."""
    # Two closings crossing each other, a form sent twice: the second is a no-op.
    BannerDismissal.objects.bulk_create(
        [BannerDismissal(user=user, year=year)], ignore_conflicts=True
    )
