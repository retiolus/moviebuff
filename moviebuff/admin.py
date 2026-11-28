from django.contrib import admin


class DeletedOnlyInCascade(admin.ModelAdmin):
    """Rows never deleted from their own page: no peer would hear of it, nor of what it takes.

    Deleting a user still sweeps them along, and its farewell tells peers.
    """

    def has_delete_permission(self, request, obj=None):
        match = getattr(request, "resolver_match", None)
        own_page = f"{self.opts.app_label}_{self.opts.model_name}_"
        if match is None or (match.url_name or "").startswith(own_page):
            return False
        return super().has_delete_permission(request, obj)
