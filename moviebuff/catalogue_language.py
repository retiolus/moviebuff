"""A title and its summary in the language of whoever is reading.

The catalogue is one row per film or series, shared by every reader, and TMDB
fills it in English unless asked otherwise — so a French reader opening Amélie
read "Amélie" over an English summary. Each row now keeps TMDB's translations
for the languages this site speaks, and a page shows the one of the reader: the
language their settings, cookie or browser picked, never a default imposed by
the server. What travels to other servers is untouched and stays the stored
title, so a note does not change with whoever happened to trigger it.
"""

from __future__ import annotations

from django.conf import settings
from django.utils.translation import get_language, pgettext_lazy

# TMDB spells a translation by language and country; where it holds several for
# one language, the country this site means by it is preferred.
PREFERRED_REGIONS = {"en": "US", "fr": "FR"}

# What a translation is asked for: TMDB calls a film's name ``title`` and a
# series' ``name``, and both are stored as ``title``.
_TITLE_KEYS = ("title", "name")


def spoken() -> list[str]:
    """Return the languages this site speaks, as TMDB's two-letter codes."""
    return [code.split("-")[0] for code, _name in settings.LANGUAGES]


def translations_from(payload, *, summary_key="overview") -> dict:
    """Pick, out of a TMDB ``translations`` section, the ones this site can show.

    Returns ``{language: {"title": …, "overview": …}}``, a field left out when
    TMDB has it empty — a missing translation falls back, an empty one would
    blank the page. ``None`` when the payload carried no such section, so a call
    made without it never erases what an earlier one stored. ``summary_key`` is
    what TMDB calls the summary: a person's is their ``biography``.
    """
    section = payload.get("translations") if isinstance(payload, dict) else None
    if not isinstance(section, dict):
        return None
    entries = section.get("translations")
    if not isinstance(entries, list):
        return None
    kept: dict[str, dict] = {}
    for language in spoken():
        region = PREFERRED_REGIONS.get(language, language.upper())
        candidates = [
            entry
            for entry in entries
            if isinstance(entry, dict) and entry.get("iso_639_1") == language
        ]
        candidates.sort(key=lambda entry: entry.get("iso_3166_1") != region)
        for entry in candidates:
            data = entry.get("data") if isinstance(entry.get("data"), dict) else {}
            words = {}
            title = next((data[key] for key in _TITLE_KEYS if data.get(key)), "")
            if isinstance(title, str) and title.strip():
                words["title"] = title.strip()
            overview = data.get(summary_key)
            if isinstance(overview, str) and overview.strip():
                words["overview"] = overview.strip()
            if words:
                kept[language] = words
                break
    return kept


def in_language(translations, field, fallback, *, native=None, language=None) -> str:
    """Return ``field`` in the reader's language, or ``fallback`` when TMDB has none.

    ``native`` is ``(original_language, original_text)``. TMDB leaves a
    translation's title empty when it is the original one, so a French reader of
    a French film found no French title and was handed the English "Amélie" for
    *Le Fabuleux Destin d'Amélie Poulain*: a work read in its own language is
    read under its own title.
    """
    language = (language or get_language() or "").split("-")[0]
    found = (translations or {}).get(language) or {}
    if found.get(field):
        return found[field]
    if native and native[0] == language and native[1]:
        return native[1]
    return fallback


# TMDB's genres, by the English names the catalogue stores them under (and a
# shelf narrows by), with the name a reader is shown. Stored and matched in
# English, shown in the reader's language: a genre picked on one page still
# matches the same word everywhere else.
GENRE_NAMES = {
    "Action": pgettext_lazy("genre", "Action"),
    "Action & Adventure": pgettext_lazy("genre", "Action & Adventure"),
    "Adventure": pgettext_lazy("genre", "Adventure"),
    "Animation": pgettext_lazy("genre", "Animation"),
    "Comedy": pgettext_lazy("genre", "Comedy"),
    "Crime": pgettext_lazy("genre", "Crime"),
    "Documentary": pgettext_lazy("genre", "Documentary"),
    "Drama": pgettext_lazy("genre", "Drama"),
    "Family": pgettext_lazy("genre", "Family"),
    "Fantasy": pgettext_lazy("genre", "Fantasy"),
    "History": pgettext_lazy("genre", "History"),
    "Horror": pgettext_lazy("genre", "Horror"),
    "Kids": pgettext_lazy("genre", "Kids"),
    "Music": pgettext_lazy("genre", "Music"),
    "Mystery": pgettext_lazy("genre", "Mystery"),
    "News": pgettext_lazy("genre", "News"),
    "Reality": pgettext_lazy("genre", "Reality"),
    "Romance": pgettext_lazy("genre", "Romance"),
    "Sci-Fi & Fantasy": pgettext_lazy("genre", "Sci-Fi & Fantasy"),
    "Science Fiction": pgettext_lazy("genre", "Science Fiction"),
    "Soap": pgettext_lazy("genre", "Soap"),
    "TV Movie": pgettext_lazy("genre", "TV Movie"),
    "Talk": pgettext_lazy("genre", "Talk"),
    "Thriller": pgettext_lazy("genre", "Thriller"),
    "War": pgettext_lazy("genre", "War"),
    "War & Politics": pgettext_lazy("genre", "War & Politics"),
    "Western": pgettext_lazy("genre", "Western"),
}


def genre_name(genre: str) -> str:
    """Name a genre in the reader's language; one TMDB adds later keeps its own word."""
    return str(GENRE_NAMES.get(genre, genre))
