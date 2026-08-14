from django.contrib import admin

from .models import ImportItem, ImportJob


@admin.register(ImportJob)
class ImportJobAdmin(admin.ModelAdmin):
    list_display = ("id", "user", "source", "state", "scanned", "total", "created_at")
    list_filter = ("source", "state")
    search_fields = ("user__username", "filename")
    readonly_fields = ("created_at", "updated_at")


@admin.register(ImportItem)
class ImportItemAdmin(admin.ModelAdmin):
    list_display = ("id", "job", "kind", "title", "year", "state", "selected")
    list_filter = ("kind", "state", "selected")
    search_fields = ("title", "source_ref")
    # A job holds hundreds of rows and each one names three catalogue objects;
    # drawing them as selects would fetch the whole catalogue per page.
    raw_id_fields = ("job", "movie", "show", "season")
