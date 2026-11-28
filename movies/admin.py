from django.contrib import admin

from moviebuff.admin import DeletedOnlyInCascade

from .models import Movie


@admin.register(Movie)
class MovieAdmin(DeletedOnlyInCascade):
    """Deleting a movie would take every member's entries about it; duplicates are merged."""
