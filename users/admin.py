from django.contrib import admin

from .models import UserProfile


@admin.register(UserProfile)
class UserProfileAdmin(admin.ModelAdmin):
    list_display = (
        "user",
        "fedi_enabled",
        "fedi_discoverable",
        "fedi_watchlist",
        "fedi_watched",
        "fedi_rating_review",
    )
    list_filter = (
        "fedi_enabled",
        "fedi_discoverable",
        "fedi_watchlist",
        "fedi_watched",
        "fedi_rating_review",
    )

