"""A title and its summary in the language of whoever is reading, from TMDB's stored translations.

What travels to other servers stays the stored title: a note must not change with who triggered it.
"""

from __future__ import annotations

from django.conf import settings
from django.utils.translation import get_language, pgettext_lazy

# TMDB spells a translation by language and country; the country this site means is preferred.
PREFERRED_REGIONS = {"en": "US", "fr": "FR"}

# TMDB calls a film's name ``title`` and a series' ``name``; both are stored as ``title``.
_TITLE_KEYS = ("title", "name")


def spoken() -> list[str]:
    return [code.split("-")[0] for code, _name in settings.LANGUAGES]


def translations_from(payload, *, summary_key="overview") -> dict:
    """Pick, out of a TMDB ``translations`` section, the ones this site can show.

    An empty field is left out (it would blank the page); ``None`` without the section.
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

    ``native`` is ``(original_language, original_text)``: a work is read under its own title.
    """
    language = (language or get_language() or "").split("-")[0]
    found = (translations or {}).get(language) or {}
    if found.get(field):
        return found[field]
    if native and native[0] == language and native[1]:
        return native[1]
    return fallback


# TMDB genres by the English names stored and matched everywhere, with the name shown to the reader.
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
    return str(GENRE_NAMES.get(genre, genre))
