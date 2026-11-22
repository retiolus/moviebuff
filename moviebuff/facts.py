"""What a title *is*, as a panel of plain facts.

The rating strip says how a title was received and the "More at" row says where
else to find it. This is the third of that family and the flattest: the record
TMDB keeps on a title — what it was called at home, whether it is finished, what
it cost and made, who produced or aired it.

Films and series are asked separately but answer in the same shape, so one
component draws both. Rows are built here rather than in the template because
most of them need a decision no template should carry: a figure that is missing
against one that is genuinely zero, a name worth showing only when it differs
from the title it sits under, an original language that is already obvious from
the title above. **A row with nothing to say is dropped rather than drawn
empty** — "when available" is the whole contract of this panel.

Nothing here queries or fetches. Every value comes off the row the page already
loaded, which is what lets the panel render on the first paint while the rating
strip is still out asking Rotten Tomatoes what it thinks.
"""

from django.utils.formats import number_format
from django.utils.translation import get_language_info
from django.utils.translation import gettext_lazy as _

from moviebuff.iso_names import country_name
from moviebuff.iso_names import language_name as iso_language_name

# TMDB's own words for where a title stands, mapped to ours so a French reader
# is not told "Returning Series". Anything it invents later falls through
# untranslated rather than disappearing.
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

# A blockbuster is sold in eighty countries and pressed by a dozen companies.
# The panel is a sidebar, not a filmography: enough to place the title, then stop.
MAX_VALUES = 8


def movie_facts(movie):
    """The rows a film's panel shows, in reading order, minus the empty ones."""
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
    """The rows a series' panel shows — the same idea, asked of a show."""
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


# --- Formatting the values a row holds --------------------------------------


def language_name(code):
    """Name a language in the reader's own, falling back to the raw TMDB code."""
    if not code:
        return ""
    try:
        return get_language_info(code)["name_translated"]
    except KeyError:
        # Django names the languages it is translated into; ISO names the rest.
        return iso_language_name(code) or code.upper()


def money(amount):
    """Group a TMDB money figure for the reader's locale, or say nothing.

    TMDB reports every figure in US dollars and writes an unknown one as zero,
    which is why a falsy amount is no amount: a film that genuinely took nothing
    is indistinguishable from one nobody has filled in, and guessing wrong in
    public is worse than staying quiet.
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
    """The flag emoji for an ISO 3166-1 alpha-2 country code."""
    if not code or len(code) != 2 or not code.isalpha():
        return ""
    return "".join(chr(0x1F1E6 + ord(letter) - ord("A")) for letter in code.upper())


# --- Reading a TMDB payload into the shape the rows expect ------------------
#
# Ingestion lives in each app's services, but the shape it must store is this
# panel's business, so the two readers that decide it are kept next to the rows
# that consume them rather than written twice, once per app.


def tmdb_countries(entries):
    """Keep the code and the name of each production country, nothing else."""
    return [
        {"code": entry.get("iso_3166_1") or "", "name": entry.get("name") or ""}
        for entry in (entries or [])
        if entry.get("name")
    ]


def tmdb_names(entries):
    """Keep just the names out of a TMDB list of companies or networks."""
    return [entry["name"] for entry in (entries or []) if entry.get("name")]


# --- Building the rows ------------------------------------------------------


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
    """The name at home, worth a row only when it is not the name above it.

    Latin-script titles usually match, so the row would be a restatement; a
    Japanese or Korean one never does, which is exactly when it is worth reading.
    """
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
    """A film's three releases, each with the icon that says which one it is.

    Theatrical is TMDB's own primary release date, already on the row; digital
    and physical are read out of the per-country release list at ingest.
    """
    kinds = (
        (movie.release_date, "ticket-perforated", _("Theatrical release")),
        (movie.digital_release_date, "cloud-arrow-down", _("Digital release")),
        (movie.physical_release_date, "disc", _("Physical release")),
    )
    return [{"date": when, "icon": icon, "note": note} for when, icon, note in kinds if when]
