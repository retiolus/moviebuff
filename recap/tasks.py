"""Drawing a recap's picture away from the request that made it.

It reads posters from TMDB, and a request never waits on a remote server.
"""

import logging

from celery import shared_task
from django.conf import settings
from django.utils import timezone, translation

from moviebuff.year_facts import revive
from moviebuff.year_page import draw
from users.models import get_or_create_profile

from .card import card_svg, chosen_titles, read_posters, render
from .models import Recap

logger = logging.getLogger(__name__)


# A handful of posters and one render: a minute is plenty, and a TMDB that
# trickles its bytes does not hold a worker for longer than that.
@shared_task(soft_time_limit=60, time_limit=90)
def draw_card(recap_id: int, made_at: str) -> bool:
    """Draw the picture of the recap made at ``made_at``; whether it was drawn.

    A recap made again in the meantime has its own task coming, so this one
    leaves it alone rather than draw a picture of facts it no longer holds.
    """
    recap = Recap.objects.select_related("user").filter(pk=recap_id).first()
    if recap is None or recap.made_at.isoformat() != made_at:
        return False
    try:
        language = get_or_create_profile(recap.user).language or settings.LANGUAGE_CODE
        with translation.override(language):
            page = draw(revive(recap.facts))
        png = render(card_svg(recap.user, page, read_posters(chosen_titles(page)), language))
    except Exception:
        # A picture is a nicety on top of a recap that already works without it.
        logger.exception("recap.card.failed recap_id=%s", recap_id)
        return False
    updated = Recap.objects.filter(pk=recap_id, made_at=recap.made_at).update(
        card=png, card_drawn_at=timezone.now()
    )
    return bool(updated)
