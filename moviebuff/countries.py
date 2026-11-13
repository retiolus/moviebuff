"""Which country's release dates a reader is shown, and which ones this server asks for.

A film opens in one country months before another, streams on a different
service in each, and reaches a disc on a day nobody outside that market has a
reason to know. So a calendar that answers "when does this come out" has to
answer *where* first, and that is settled here — once, because the countries
this server fetches from TMDB and the country a reader is shown have to be the
same list. When they are not, a member is offered a country nothing was ever
stored for, and the page confidently prints a flag over dates that came from
somewhere else.

The list is short and hand-written. It is a picker, not a gazetteer: the
countries this site's two languages are read in, and the markets a release date
is actually published for. Nothing is added to ``requirements.txt`` for it.
"""

from django.conf import settings
from django.core.cache import cache
from django.utils.translation import gettext_lazy as _

# ISO 3166-1 alpha-2, which is what TMDB keys its release dates and its watch
# providers by, so the code stored here is the code sent back to it.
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

# The orders a date is written in, in figures, and the countries that do not
# put the day first, from the Unicode CLDR's short date formats.
DATE_ORDERS = ("dmy", "mdy", "ymd")
COUNTRY_DATE_ORDERS = {"US": "mdy", "CA": "ymd", "JP": "ymd", "KR": "ymd", "SE": "ymd"}

# Where a member who has never opened the setting is assumed to be reading from.
# A guess, and the only one available: the language is the one thing they have
# said, and a French reader is far likelier to want French release dates than
# the American ones TMDB leads with. Wrong for a French speaker in Montreal,
# which is exactly why the setting exists.
LANGUAGE_COUNTRY = {"fr": "FR", "en": "US"}

# The set changes when somebody saves a country, and a calendar renders often.
# An hour is short enough that a new choice is served the same afternoon and
# long enough that the query is not run per page.
_SERVED_CACHE_KEY = "calendar:countries"
_SERVED_CACHE_SECONDS = 60 * 60


def country_name(code):
    """The reader's word for a country, or the bare code for one nobody named."""
    return dict(COUNTRIES).get((code or "").upper(), code or "")


def date_order(country: str) -> str:
    """The order a date is written in, in figures, where ``country`` is: "dmy", "mdy" or "ymd"."""
    return COUNTRY_DATE_ORDERS.get(country, "dmy")


def reference_country(profile, language=""):
    """Which country's release dates ``profile`` is shown, never empty.

    The stored choice wins. Failing that the language they read the site in
    decides, and failing that the server's own default — so a member who has
    never opened Settings still gets a calendar rather than a page of blanks.

    Nothing derived is ever written back. The language switcher updates the
    column with ``.update()`` and fires no signal, so a country worked out and
    stored today would outlive the language it was worked out from.
    """
    stored = (getattr(profile, "country", "") or "").upper()
    if stored in dict(COUNTRIES):
        return stored
    return implied_country(language)


def implied_country(language=""):
    """The country a language stands for, or the server's default."""
    tongue = (language or settings.LANGUAGE_CODE or "").split("-")[0].lower()
    return LANGUAGE_COUNTRY.get(tongue) or default_country()


def default_country():
    """The country this server answers for when nothing else says.

    Not inferred from ``LANGUAGE_CODE``: it falls back to ``en`` and neither of
    the two languages carries a territory subtag, so nothing in the settings
    knows where this server is.
    """
    country = (settings.CALENDAR_COUNTRY or "").upper()
    return country if country in dict(COUNTRIES) else "FR"


def served_countries():
    """Every country this server keeps release dates for.

    What bounds the per-country rows: they exist for the countries somebody here
    actually reads in, and not for the two hundred TMDB would hand over. Three
    sources, because a reader can arrive at a country three ways — the server's
    own default, the one their language implies while they have chosen nothing,
    and the one they chose.
    """
    served = cache.get(_SERVED_CACHE_KEY)
    if served is not None:
        return served
    from users.models import UserProfile

    served = {default_country()}
    # The implied countries are in whether or not anybody is reading in that
    # language today. Leaving them out is how a member who never opens Settings
    # ends up with a flag over dates nothing was ever fetched for.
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
    """Drop the cached set, so a country just chosen is fetched on the next pass."""
    cache.delete(_SERVED_CACHE_KEY)
