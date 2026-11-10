"""What follows here from something that happened elsewhere."""

from django.dispatch import receiver

from movies.services import movie_merging

from .models import TitleLink


@receiver(movie_merging)
def carry_links_over_to_the_film_kept(sender, keep, drop, **kwargs):
    """Keep a link when its film is merged, or the row it was deleted with is the link."""
    TitleLink.objects.filter(movie=drop).update(movie=keep)
