"""Static files named after their content, so a browser may keep each one for good."""

from __future__ import annotations

from django.contrib.staticfiles.storage import ManifestStaticFilesStorage


class HashedStaticStorage(ManifestStaticFilesStorage):
    """Django's manifest storage, leaving as written a file a stylesheet names but nobody ships.

    Bootstrap names source maps, and Bootstrap Icons a .woff font, that are not fetched here.
    """

    def hashed_name(self, name, content=None, filename=None):
        try:
            return super().hashed_name(name, content, filename)
        except ValueError:
            if content is not None:
                raise
            return name
