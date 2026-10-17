from django.dispatch import receiver

from movies.services import movie_merging

from .services import entries_follow_merged_movie


@receiver(movie_merging)
def _carry_list_entries(sender, *, keep, drop, **kwargs):
    entries_follow_merged_movie(keep=keep, drop=drop)
