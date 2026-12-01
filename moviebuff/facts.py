"""What a title *is*, as a panel of plain facts read off the row the page already loaded.

A row with nothing to say is dropped rather than drawn empty. Nothing here queries or fetches.
"""

from django.utils.formats import number_format
from django.utils.translation import get_language_info
from django.utils.translation import gettext_lazy as _

from moviebuff.iso_names import country_name
from moviebuff.iso_names import language_name as iso_language_name

# TMDB's status words mapped to ours; an unknown one falls through untranslated.
STATUS_LABELS = {
    "Rumored": _("Rumoured"),
    "Planned": _("Planned"),
    "In Production": _("In production"),
    "Post Production": _("Post-production"),
    "Released": _("Released"),
    "Canceled": _("Cancelled"),
    "Returning Series": _("Returning series"),
    "Ended": _("Ended"),
    "Pilot": _("Pilot"),
}

# The panel is a sidebar, not a filmography: enough to place the title.
MAX_VALUES = 8


def movie_facts(movie):
    return _rows(
        ("original_title", _("Original title"), _original_title(movie, movie.display_title)),
        ("status", _("Status"), _status(movie.status)),
        ("release_dates", _("Release dates"), _release_dates(movie)),
        ("revenue", _("Revenue"), _text(money(movie.revenue))),
        ("budget", _("Budget"), _text(money(movie.budget))),
        ("language", _("Original language"), _text(language_name(movie.original_language))),
        ("countries", _("Production countries"), _countries(movie.production_countries)),
        ("studios", _("Studios"), _names(movie.studios)),
    )


def show_facts(show):
    return _rows(
        ("original_title", _("Original title"), _original_title(show, show.display_title)),
        ("series_type", _("Series type"), _text(_("Anime") if show.is_anime else "")),
        ("status", _("Status"), _status(show.status)),
        ("first_air_date", _("First air date"), _date(show.first_air_date)),
        ("next_air_date", _("Next air date"), _date(show.next_air_date)),
        ("runtime", _("Episode runtime"), _runtime(show.episode_runtime)),
        ("language", _("Original language"), _text(language_name(show.original_language))),
        ("countries", _("Production countries"), _countries(show.production_countries)),
        ("networks", _("Networks"), _names(show.networks)),
    )


def language_name(code):
    if not code:
        return ""
    try:
        return get_language_info(code)["name_translated"]
    except KeyError:
        # Django names the languages it is translated into; ISO names the rest.
        return iso_language_name(code) or code.upper()


def money(amount):
    """Group a TMDB money figure for the reader's locale, or say nothing.

    TMDB writes an unknown figure as zero, so a falsy amount is no amount.
    """
    try:
        amount = int(amount)
    except (TypeError, ValueError):
        return ""
    if amount <= 0:
        return ""
    # Translators: a sum of money in US dollars, e.g. "$465,516,248".
    return _("$%(amount)s") % {"amount": number_format(amount, force_grouping=True)}


def flag(code):
    if not code or len(code) != 2 or not code.isalpha():
        return ""
    return "".join(chr(0x1F1E6 + ord(letter) - ord("A")) for letter in code.upper())


def tmdb_countries(entries):
    return [
        {"code": entry.get("iso_3166_1") or "", "name": entry.get("name") or ""}
        for entry in (entries or [])
        if entry.get("name")
    ]


def tmdb_names(entries):
    return [entry["name"] for entry in (entries or []) if entry.get("name")]


# TMDB's ``adult`` flag marks pornography only: ecchi or softcore is a keyword, if anything.
ADULT_KEYWORDS = frozenset(
    {"ecchi", "hentai", "softcore", "erotica", "erotic movie", "sexploitation", "pornography"}
)


def tmdb_adult(data) -> bool | None:
    """Whether a TMDB answer says the title is sexual content, from its flag and keywords.

    ``None`` when the answer carries neither, which must not be taken for "no".
    """
    keywords = data.get("keywords")
    if keywords is None and "adult" not in data:
        return None
    # A film's keywords come as {"keywords": [...]}, a series' as {"results": [...]}.
    entries = (keywords or {}).get("keywords") or (keywords or {}).get("results") or []
    named = {str(entry.get("name") or "").casefold() for entry in entries}
    return bool(data.get("adult")) or not named.isdisjoint(ADULT_KEYWORDS)


def _rows(*candidates):
    return [
        {"key": key, "label": label, "values": values}
        for key, label, values in candidates
        if values
    ]


def _text(value):
    return [{"text": value}] if value else []


def _date(value):
    return [{"date": value}] if value else []


def _runtime(minutes):
    if not minutes:
        return []
    return [{"text": _("%(minutes)s minutes") % {"minutes": minutes}}]


def _status(value):
    return _text(STATUS_LABELS.get(value, value))


def _original_title(subject, title):
    """The name at home, worth a row only when it is not the name above it."""
    original = (getattr(subject, "original_title", "") or "").strip()
    if not original or original == (title or "").strip():
        return []
    return [{"text": original}]


def _countries(countries):
    values = []
    for entry in (countries or [])[:MAX_VALUES]:
        code = (entry or {}).get("code") or ""
        said = (entry or {}).get("name") or ""
        if not said:
            continue
        # TMDB's name, which is English, only for a code ISO never gave.
        name = country_name(code, said)
        values.append({"text": name, "flag": flag(code)})
    return values


def _names(names):
    return [{"text": name} for name in (names or [])[:MAX_VALUES] if name]


def _release_dates(movie):
    """A film's three releases, each with the icon that says which one it is."""
    kinds = (
        (movie.release_date, "ticket-perforated", _("Theatrical release")),
        (movie.digital_release_date, "cloud-arrow-down", _("Digital release")),
        (movie.physical_release_date, "disc", _("Physical release")),
    )
    return [{"date": when, "icon": icon, "note": note} for when, icon, note in kinds if when]
