"""The two forms an import is driven by: what to read, and what to keep."""

from __future__ import annotations

from django import forms
from django.template.defaultfilters import filesizeformat
from django.utils.translation import gettext_lazy as _

from imports.sources import SOURCE_CHOICES

# What a member's own export can plausibly weigh. A Letterboxd zip of a decade
# is a few hundred kilobytes and a MyAnimeList list a few dozen; this is room to
# spare, and a bound on what an upload may cost this server.
MAX_UPLOAD_BYTES = 8 * 1024 * 1024


class UploadForm(forms.Form):
    """Which service the file came from, and the file."""

    # Hidden: each service's page says which file it asks for, so the member
    # never has to say it again.
    source = forms.ChoiceField(choices=SOURCE_CHOICES, widget=forms.HiddenInput)
    # Drawn by each service's own way in, which names the step it is part of.
    export = forms.FileField()

    def clean_export(self):
        export = self.cleaned_data["export"]
        if export.size > MAX_UPLOAD_BYTES:
            raise forms.ValidationError(
                _("That file is larger than %(limit)s, which no export should be.")
                % {"limit": filesizeformat(MAX_UPLOAD_BYTES)}
            )
        return export
