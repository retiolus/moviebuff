"""Drawing a recap's pictures away from the request: they read posters from TMDB."""

import logging

from celery import shared_task
from django.utils import translation

from moviebuff.time_zones import counting_days_for
from moviebuff.year_facts import revive
from moviebuff.year_page import draw
from users.models import language_of

from . import services, stories
from .card import POSTERS, Posters, card_svg, chosen_titles, read_posters, render
from .models import Recap

logger = logging.getLogger(__name__)


# A wall of posters and six renders; a TMDB trickling its bytes holds no worker longer.
@shared_task(soft_time_limit=180, time_limit=240)
def draw_card(recap_id: int, made_at: str, language: str = "") -> bool:
    """Draw the pictures of the recap made at ``made_at``, in ``language``; whether they were kept.

    A recap made again since has its own task coming, so this one leaves it alone.
    """
    recap = Recap.objects.select_related("user").defer("card").filter(pk=recap_id).first()
    if recap is None or recap.made_at.isoformat() != made_at:
        return False
    language = language or language_of(recap.user)
    posters = Posters()
    try:
        with translation.override(language), counting_days_for(recap.user):
            page = draw(revive(recap.facts), recap.stops_on())
        images = read_posters(chosen_titles(page), posters, POSTERS)
        card = render(card_svg(recap.user, page, images, language))
    except Exception:
        # Pictures are a nicety on top of a recap that already works without them.
        logger.exception("recap.card.failed recap_id=%s", recap_id)
        return False
    drawn = []
    for moment, svg in stories.story_svgs(recap.user, page, posters, language):
        try:
            drawn.append((moment, render(svg, stories.WIDTH, stories.HEIGHT)))
        except Exception:
            # The other pictures, and the link's preview, stand without this one.
            logger.exception("recap.story.failed recap_id=%s moment=%s", recap_id, moment)
    return services.keep_pictures(
        recap_id=recap_id, made_at=recap.made_at, card=card, stories=drawn
    )
