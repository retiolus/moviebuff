"""The two forms an import is driven by: what to read, and what to keep."""

from __future__ import annotations

from django import forms
from django.template.defaultfilters import filesizeformat
from django.utils.translation import gettext_lazy as _

from imports.sources import source, uploaded_sources

# Bounds an upload's cost, counted over every file of an export sent in parts; a source may
# raise it with `Source.max_bytes`.
MAX_UPLOAD_BYTES = 8 * 1024 * 1024


def part_field(key: str) -> str:
    """The name of the field one part of an export is sent in."""
    return f"export_{key}"


class UploadForm(forms.Form):
    """Which service the file came from, and the file (or files, by kind).

    ``upload`` is what the source's reader is handed: one file, or each part's files by key.
    """

    # Hidden: each service's page says which file it asks for.
    source = forms.ChoiceField(
        choices=lambda: [(found.key, found.label) for found in uploaded_sources()],
        widget=forms.HiddenInput,
    )
    # Not required by the field itself: a source sent in parts uses its own.
    export = forms.FileField(required=False)

    def clean(self):
        cleaned = super().clean()
        found = source(cleaned.get("source") or "")
        if found is None:
            return cleaned
        if found.parts:
            upload = {
                part.key: self.files.getlist(part_field(part.key))[: None if part.many else 1]
                for part in found.parts
            }
            files = [chosen for of_part in upload.values() for chosen in of_part]
        else:
            upload = cleaned.get("export")
            files = [upload] if upload else []
        if not files:
            self.add_error("export", self.fields["export"].error_messages["required"])
            return cleaned
        limit = found.max_bytes or MAX_UPLOAD_BYTES
        if sum(chosen.size for chosen in files) > limit:
            self.add_error(
                "export",
                _("That file is larger than %(limit)s, which no export should be.")
                % {"limit": filesizeformat(limit)},
            )
            return cleaned
        cleaned["upload"] = upload
        cleaned["filename"] = ", ".join(chosen.name or "" for chosen in files)
        return cleaned
