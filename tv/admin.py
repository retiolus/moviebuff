"""Admin registration for the TV catalogue and tracking."""

from django.contrib import admin

from moviebuff.admin import DeletedOnlyInCascade

from .models import (
    FediRemoteTvReview,
    TvEpisode,
    TvExternalId,
    TvProgress,
    TvSeason,
    TvShow,
    TvSourceNumbering,
    TvWatch,
    TvWatchlist,
)


@admin.register(TvShow)
class TvShowAdmin(DeletedOnlyInCascade):
    list_display = ("title", "tmdb_id", "first_air_date", "is_anime")
    search_fields = ("title", "tmdb_id")
    list_filter = ("is_anime",)


@admin.register(TvSeason)
class TvSeasonAdmin(DeletedOnlyInCascade):
    list_display = ("show", "season_number", "name", "air_date")
    search_fields = ("show__title",)


@admin.register(TvEpisode)
class TvEpisodeAdmin(DeletedOnlyInCascade):
    list_display = ("season", "episode_number", "name", "tmdb_episode_id", "air_date")
    search_fields = ("name", "tmdb_episode_id")


@admin.register(TvWatchlist)
class TvWatchlistAdmin(DeletedOnlyInCascade):
    list_display = ("user", "level", "added_date")


@admin.register(TvProgress)
class TvProgressAdmin(DeletedOnlyInCascade):
    list_display = ("user", "level", "state", "updated_at")
    list_filter = ("state",)


@admin.register(TvWatch)
class TvWatchAdmin(DeletedOnlyInCascade):
    list_display = ("user", "level", "watched_date", "rating", "source")
    list_filter = ("source",)


admin.site.register(TvExternalId)
admin.site.register(TvSourceNumbering)
admin.site.register(FediRemoteTvReview)
