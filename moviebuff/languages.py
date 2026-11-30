"""The language a member's own words are in; only a review or a reply carries one."""

import unicodedata
from functools import cache

from django import forms
from django.conf import settings
from django.conf.locale import LANG_INFO
from django.db import models
from django.utils.translation import gettext_lazy as _

# A primary subtag (BCP 47 §2.2.1): three letters for a language ISO 639-1 never named.
LANGUAGE_MAX_LENGTH = 3

# The source language of every string, whatever the server's default for its pages.
SENTENCE_FALLBACK = "en"


def language_field() -> models.CharField:
    """The column holding the language a row's words are in; empty when nobody said."""
    return models.CharField(max_length=LANGUAGE_MAX_LENGTH, blank=True, default="", db_default="")


@cache
def language_choices() -> list[tuple[str, str]]:
    """Every language Django can name by its primary subtag, each in itself and capitalised."""
    named = {
        code: _headed(info["name_local"])
        for code, info in LANG_INFO.items()
        if "-" not in code and "name_local" in info
    }
    return sorted({**named, **_NAMED_OTHERWISE}.items(), key=lambda item: _unaccented(item[1]))


# Django names Chinese only by its two scripts (a peer filters by the language), Basque in English.
_NAMED_OTHERWISE = {"zh": "中文", "eu": "Euskara"}


def _headed(name: str) -> str:
    first = name[:1]
    # Only Latin: an initial raised in Georgian is another alphabet altogether.
    if first and unicodedata.name(first, "").startswith("LATIN"):
        return first.upper() + name[1:]
    return name


def _unaccented(name: str) -> str:
    decomposed = unicodedata.normalize("NFKD", name)
    return "".join(char for char in decomposed if not unicodedata.combining(char)).casefold()


def base_language(tag: object) -> str:
    """Return the primary subtag of a BCP 47 tag, or ``""`` when it names no language.

    ``und`` is a language nobody knows (AS2 Core §4.7).
    """
    if not isinstance(tag, str):
        return ""
    primary = tag.strip().replace("_", "-").split("-", 1)[0].lower()
    if (
        primary == "und"
        or not 2 <= len(primary) <= LANGUAGE_MAX_LENGTH
        or not (primary.isascii() and primary.isalpha())
    ):
        return ""
    return primary


def sentence_language(language: str) -> str:
    """Return the language the server writes its own sentence in, beside words in ``language``.

    The review's own when the interface is translated into it, English otherwise.
    """
    served = {code for code, _name in settings.LANGUAGES}
    return language if language in served else SENTENCE_FALLBACK


def language_form_field() -> forms.ChoiceField:
    """The language a member's words are in; blank when the review has no language."""
    return forms.ChoiceField(
        label=_("Language"),
        choices=[("", "—"), *language_choices()],
        required=False,
        widget=forms.Select(attrs={"class": "form-select form-select-sm w-auto"}),
    )
