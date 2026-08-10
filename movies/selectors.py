"""Read queries about films, logs and reviews."""

from django.db.models import Avg, Count

from .models import Watched


def member_rating(movie):
    """Return the average rating members gave ``movie`` and how many rated it."""
    stats = Watched.objects.filter(movie=movie, rating__isnull=False).aggregate(
        average=Avg('rating'), count=Count('rating')
    )
    return stats['average'], stats['count']


def film_reviews(movie, exclude_user=None):
    """Return the reviews written about ``movie``, most recent first."""
    reviews = (
        Watched.objects.filter(movie=movie)
        .exclude(review='')
        .select_related('user', 'user__userprofile')
        .order_by('-watched_date')
    )
    if exclude_user is not None:
        reviews = reviews.exclude(user=exclude_user)
    return reviews
