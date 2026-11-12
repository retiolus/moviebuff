import datetime

from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import get_language
from django.utils.translation import gettext as _

from fedi.services.tv import episode_code
from fedi.utils import absolute_url
from moviebuff.ratings import person_links
from moviebuff.search import may_search, out_of_budget
from moviebuff.shelves import FILMOGRAPHY, read_shelves
from moviebuff.throttle import client_address, log_in_first, may_reach_out

from .crafts import department_label
from .filmography import (
    cached_page,
    held_page,
    person_from_tmdb,
    read_page,
    sections_of,
    seen_by,
    sign_in_to_open,
)
from .models import Person
from .selectors import SUBJECTS, credits_of

# How many trades the head of a person's page counts, beside their whole tally.
TRADES_COUNTED = 3


def person(request, person_id):
    person = get_object_or_404(Person, pk=person_id)
    language = _language()
    page = cached_page(person, language)
    reaches_out = may_reach_out(request)
    # Reading a person costs a call to TMDB on the key the search spends, and a
    # page nobody here has opened yet is one a client can ask for by counting:
    # a visitor is shown the titles held here, and a member past the budget the
    # person without their filmography.
    held_only = page is None and not reaches_out
    if held_only:
        page = held_page(person)
    elif page is None and may_search(client_address(request)):
        page = read_page(person, language)
    sections = sections_of(page, person.known_for_department) if page else []
    cards = [card for section in sections for card in section.works]
    titles = seen_by(request.user, cards)
    if not reaches_out:
        sign_in_to_open(cards)
    # Counted before the form narrows anything: what the person did, not what is shown.
    trades = [(section.key, section.label, len(section.works)) for section in sections]
    birthday, deathday = _date(page, "birthday"), _date(page, "deathday")
    # One form reads every trade at once; a trade left with nothing goes.
    grids, shelf = read_shelves(request, FILMOGRAPHY, [section.works for section in sections])
    for section, works in zip(sections, grids, strict=True):
        section.works = works
    return render(
        request,
        "people/person.html",
        {
            "person": person,
            "canonical_url": absolute_url(person.get_absolute_url()),
            "page": page,
            "held_only": held_only,
            "birthday": birthday,
            "deathday": deathday,
            "age": _age(birthday, deathday),
            "trades": trades[:TRADES_COUNTED],
            "more_at": person_links(
                tmdb_id=person.tmdb_id, imdb_id=(page or {}).get("imdb_id", "")
            ),
            "known_for": department_label(person.known_for_department),
            "sections": [section for section in sections if section.works],
            "shown_trades": {section.key for section in sections if section.works},
            "shelf": shelf,
            "seen": sum(1 for shelf_of in titles.values() if shelf_of),
            "work_count": len(titles),
        },
    )


def _age(born, died):
    """How old somebody is, or was when they died; ``None`` without a birthday."""
    if born is None:
        return None
    end = died or timezone.localdate()
    return end.year - born.year - ((end.month, end.day) < (born.month, born.day))


def _language() -> str:
    return (get_language() or "en").split("-")[0]


def _date(page, key):
    try:
        return datetime.date.fromisoformat((page or {}).get(key) or "")
    except ValueError:
        return None


def person_tmdb_redirect(request, tmdb_id):
    """Take a TMDB person to their page here, giving them one the first time.

    The id is the client's to choose, so a person nobody here has opened costs a
    call to TMDB: a visitor is asked to sign in first, and a member spends from
    the search's budget, as for a film
    (:func:`movies.views.handle_tmdb_redirect`); one already here costs nothing.
    """
    person = Person.objects.filter(tmdb_id=tmdb_id).first()
    if person is None:
        if not may_reach_out(request):
            return redirect(log_in_first(request.get_full_path()))
        if response := out_of_budget(request):
            return response
        person = person_from_tmdb(tmdb_id, _language())
    if person is None:
        raise Http404(_("That person could not be found."))
    return redirect(person)


def subject_credits(request, kind, subject_id):
    """Everyone credited on a film, a series, a season or an episode."""
    if kind not in SUBJECTS:
        raise Http404
    subject = get_object_or_404(SUBJECTS[kind], pk=subject_id)
    trail = _trail(kind, subject)
    return render(
        request,
        "people/credits.html",
        {
            "subject": subject,
            "trail": trail,
            # An episode's own step is only its code: the page says whose it is.
            "subject_name": " · ".join(step["label"] for step in trail[1:]),
            "credits": credits_of(subject),
        },
    )


def _trail(kind, subject) -> list[dict]:
    """The pages above a title's full credits, from the search down to the title."""
    if kind in ("movie", "show"):
        steps = [(subject.get_absolute_url(), subject.display_title)]
    else:
        season = subject if kind == "season" else subject.season
        steps = [
            (season.show.get_absolute_url(), season.show.display_title),
            (season.get_absolute_url(), season.label),
        ]
        if kind == "episode":
            code = episode_code(season.season_number, subject.episode_number)
            steps.append((subject.get_absolute_url(), code))
    return [
        {"url": url, "label": label} for url, label in [(reverse("search"), _("Search")), *steps]
    ]
