import logging

from django.db import DatabaseError
from django.dispatch import receiver

from movies.services import movie_read
from tv.services.catalogue import season_read, show_read

from .services import store_movie_credits, store_season_credits, store_show_credits

logger = logging.getLogger(__name__)


# Credits are a part of what a page shows, never what it stands on: a page, a
# peer's entry being filed or an import must not fail because who acted in a
# title could not be written. Each write is its own savepoint, so a transaction
# around it goes on as if it had not been tried.


@receiver(movie_read)
def keep_movie_credits(sender, movie, payload, **kwargs):
    try:
        store_movie_credits(movie, payload)
    except DatabaseError:
        logger.exception("people.credits.failed movie=%s", movie.pk)


@receiver(show_read)
def keep_show_credits(sender, show, payload, **kwargs):
    try:
        store_show_credits(show, payload)
    except DatabaseError:
        logger.exception("people.credits.failed show=%s", show.pk)


@receiver(season_read)
def keep_season_credits(sender, season, payload, **kwargs):
    try:
        store_season_credits(season, payload)
    except DatabaseError:
        logger.exception("people.credits.failed season=%s", season.pk)
