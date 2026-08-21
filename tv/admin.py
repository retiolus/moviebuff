"""Admin registration for the TV catalogue and tracking."""

from django.contrib import admin

from .models import (
    FediRemoteTvReview,
    TvEpisode,
    TvExternalId,
    TvInboxEvent,
    TvProgress,
    TvSeason,
    TvShow,
    TvSourceNumbering,
    TvSyncJob,
    TvWatch,
    TvWatchlist,
)


@admin.register(TvShow)
class TvShowAdmin(admin.ModelAdmin):
    list_display = ("title", "tmdb_id", "first_air_date", "is_anime")
    search_fields = ("title", "tmdb_id")
    list_filter = ("is_anime",)


@admin.register(TvSeason)
class TvSeasonAdmin(admin.ModelAdmin):
    list_display = ("show", "season_number", "name", "air_date")
    search_fields = ("show__title",)


@admin.register(TvEpisode)
class TvEpisodeAdmin(admin.ModelAdmin):
    list_display = ("season", "episode_number", "name", "tmdb_episode_id", "air_date")
    search_fields = ("name", "tmdb_episode_id")


@admin.register(TvWatchlist)
class TvWatchlistAdmin(admin.ModelAdmin):
    list_display = ("user", "level", "added_date")


@admin.register(TvProgress)
class TvProgressAdmin(admin.ModelAdmin):
    list_display = ("user", "level", "state", "updated_at")
    list_filter = ("state",)


@admin.register(TvWatch)
class TvWatchAdmin(admin.ModelAdmin):
    list_display = ("user", "level", "watched_date", "rating", "source")
    list_filter = ("source",)


admin.site.register(TvExternalId)
admin.site.register(TvSourceNumbering)
admin.site.register(TvSyncJob)
admin.site.register(TvInboxEvent)
admin.site.register(FediRemoteTvReview)
