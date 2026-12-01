"""Drawing a recap's picture away from the request: it reads posters from TMDB."""

import logging

from celery import shared_task
from django.utils import timezone, translation

from moviebuff.time_zones import counting_days_for
from moviebuff.year_facts import revive
from moviebuff.year_page import draw
from users.models import language_of

from .card import card_svg, chosen_titles, read_posters, render
from .models import Recap

logger = logging.getLogger(__name__)


# A handful of posters and one render; a TMDB trickling its bytes holds no worker longer.
@shared_task(soft_time_limit=60, time_limit=90)
def draw_card(recap_id: int, made_at: str, language: str = "") -> bool:
    """Draw the picture of the recap made at ``made_at``, in ``language``; whether it was drawn.

    A recap made again since has its own task coming, so this one leaves it alone.
    """
    recap = Recap.objects.select_related("user").filter(pk=recap_id).first()
    if recap is None or recap.made_at.isoformat() != made_at:
        return False
    try:
        language = language or language_of(recap.user)
        with translation.override(language), counting_days_for(recap.user):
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
