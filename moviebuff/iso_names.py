"""Countries and languages named in the reader's language, as ISO names them.

The names and their translations are the iso-codes project's, as pycountry ships
them: every language the site may be read in has them already, so nobody
translates a country here. A country gone since — the Soviet Union, Yugoslavia
— is one TMDB still files old films under, and ISO keeps it among its former
countries.
"""

from __future__ import annotations

import functools
import gettext

import pycountry
from django.conf import settings
from django.utils.functional import lazy
from django.utils.translation import get_language, to_locale

# TMDB's codes for countries gone since, as ISO 3166-3 numbers them now.
_FORMER = {
    "SU": "SUHH",
    "YU": "YUCS",
    "CS": "CSXX",
    "XC": "CSHH",
    "XG": "DDDE",
    "AN": "ANHH",
}
# A language TMDB names by a code of its own: Cantonese.
_TMDB_LANGUAGES = {"cn": "yue"}


@functools.cache
def _catalogue(domain: str, locale: str) -> gettext.NullTranslations:
    return gettext.translation(domain, pycountry.LOCALES_DIR, languages=[locale], fallback=True)


def _translated(domain: str, english: str) -> str:
    locale = to_locale(get_language() or settings.LANGUAGE_CODE)
    return _catalogue(domain, locale).gettext(english)


def country_name(code: str, fallback: str = "") -> str:
    """The reader's word for a country, else ``fallback``, else the bare code."""
    code = (code or "").upper()
    if (country := pycountry.countries.get(alpha_2=code)) is not None:
        return _translated("iso3166-1", getattr(country, "common_name", None) or country.name)
    if code in _FORMER:
        former = pycountry.historic_countries.get(alpha_4=_FORMER[code])
        return _translated("iso3166-3", former.name)
    return fallback or code


# For names read when a module loads, such as the choices of a form.
lazy_country_name = lazy(country_name, str)


def language_name(code: str) -> str | None:
    """The reader's word for a language TMDB names by ``code``, or ``None``."""
    if code in _TMDB_LANGUAGES:
        language = pycountry.languages.get(alpha_3=_TMDB_LANGUAGES[code])
    else:
        language = pycountry.languages.get(alpha_2=code)
    if language is None:
        return None
    name = _translated("iso639-3", language.name)
    return name[:1].upper() + name[1:]
