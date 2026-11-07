from django.db.models.signals import pre_delete
from django.dispatch import receiver

from fedi.list_cards import works_on_our_lists
from movies.models import Movie
from movies.services import movie_merging
from tv.models import TvShow

from .selectors import first_works
from .services import entries_follow_merged_movie, work_leaves_its_lists


@receiver(movie_merging)
def _carry_list_entries(sender, *, keep, drop, **kwargs):
    entries_follow_merged_movie(keep=keep, drop=drop)


# Before the delete, inside the collector's transaction: the lists are locked
# ahead of the entries the cascade takes, the order every other write keeps. A
# receiver on ListEntry instead would cost each list and account deletion its
# single-statement delete of the entries.
@receiver(pre_delete, sender=Movie)
def _films_lists_change(sender, instance, **kwargs):
    work_leaves_its_lists(movie=instance)


@receiver(pre_delete, sender=TvShow)
def _series_lists_change(sender, instance, **kwargs):
    work_leaves_its_lists(show=instance)


@receiver(works_on_our_lists)
def _posters_of_our_lists(sender, *, paths, **kwargs):
    return first_works(paths)
