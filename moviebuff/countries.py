"""Which country's release dates a reader is shown and this server fetches: one list, so they agree.

Hand-written and short: a picker, not a gazetteer.
"""

from django.conf import settings
from django.core.cache import cache
from django.utils.translation import gettext_lazy as _

# ISO 3166-1 alpha-2, which TMDB keys release dates and watch providers by.
COUNTRIES = (
    ("FR", _("France")),
    ("BE", _("Belgium")),
    ("CH", _("Switzerland")),
    ("CA", _("Canada")),
    ("LU", _("Luxembourg")),
    ("GB", _("United Kingdom")),
    ("IE", _("Ireland")),
    ("US", _("United States")),
    ("AU", _("Australia")),
    ("NZ", _("New Zealand")),
    ("DE", _("Germany")),
    ("AT", _("Austria")),
    ("NL", _("Netherlands")),
    ("ES", _("Spain")),
    ("PT", _("Portugal")),
    ("IT", _("Italy")),
    ("PL", _("Poland")),
    ("SE", _("Sweden")),
    ("NO", _("Norway")),
    ("DK", _("Denmark")),
    ("FI", _("Finland")),
    ("BR", _("Brazil")),
    ("MX", _("Mexico")),
    ("JP", _("Japan")),
    ("KR", _("South Korea")),
)

# Date orders in figures, and the countries that do not put the day first (Unicode CLDR).
DATE_ORDERS = ("dmy", "mdy", "ymd")
COUNTRY_DATE_ORDERS = {"US": "mdy", "CA": "ymd", "JP": "ymd", "KR": "ymd", "SE": "ymd"}

# Assumed country for a member who never opened the setting: French readers want French dates, not
# TMDB's American ones.
LANGUAGE_COUNTRY = {"fr": "FR", "en": "US"}

# The set changes when somebody saves a country; an hour avoids a query per page.
_SERVED_CACHE_KEY = "calendar:countries"
_SERVED_CACHE_SECONDS = 60 * 60


def country_name(code):
    return dict(COUNTRIES).get((code or "").upper(), code or "")


def date_order(country: str) -> str:
    return COUNTRY_DATE_ORDERS.get(country, "dmy")


def reference_country(profile, language=""):
    """Which country's release dates ``profile`` is shown, never empty.

    Nothing derived is written back: the language switcher fires no signal.
    """
    stored = (getattr(profile, "country", "") or "").upper()
    if stored in dict(COUNTRIES):
        return stored
    return implied_country(language)


def implied_country(language=""):
    tongue = (language or settings.LANGUAGE_CODE or "").split("-")[0].lower()
    return LANGUAGE_COUNTRY.get(tongue) or default_country()


def default_country():
    """The country this server answers for when nothing else says.

    Not inferred from ``LANGUAGE_CODE``: neither language carries a territory subtag.
    """
    country = (settings.CALENDAR_COUNTRY or "").upper()
    return country if country in dict(COUNTRIES) else "FR"


def served_countries():
    """Every country this server keeps release dates for: default, language-implied and chosen."""
    served = cache.get(_SERVED_CACHE_KEY)
    if served is not None:
        return served
    from users.models import UserProfile

    served = {default_country()}
    # Implied countries are always in, or a member who never opens Settings gets a flag over dates
    # never fetched.
    served.update(
        LANGUAGE_COUNTRY[code] for code, _name in settings.LANGUAGES if code in LANGUAGE_COUNTRY
    )
    served.update(
        code.upper()
        for code in UserProfile.objects.exclude(country="").values_list("country", flat=True)
        if code
    )
    served &= set(dict(COUNTRIES))
    cache.set(_SERVED_CACHE_KEY, served, _SERVED_CACHE_SECONDS)
    return served


def forget_served_countries():
    cache.delete(_SERVED_CACHE_KEY)
