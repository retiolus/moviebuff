import datetime

from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.utils.translation import get_language

from fedi.utils import absolute_url
from moviebuff.ratings import person_links
from moviebuff.search import may_search
from moviebuff.throttle import client_address

from .crafts import department_label
from .filmography import cached_page, read_page, sections_of, seen_by
from .models import Person

# How many trades the head of a person's page counts, beside their whole tally.
TRADES_COUNTED = 3


def person(request, person_id):
    person = get_object_or_404(Person, pk=person_id)
    language = _language()
    page = cached_page(person, language)
    # Reading a person costs a call to TMDB on the key the search spends, and a
    # page nobody here has opened yet is one a client can ask for by counting;
    # past the budget the person still shows, without their filmography.
    if page is None and may_search(client_address(request)):
        page = read_page(person, language)
    sections = sections_of(page, person.known_for_department) if page else []
    titles = seen_by(request.user, [card for section in sections for card in section.works])
    trades = [(section.key, section.label, len(section.works)) for section in sections]
    birthday, deathday = _date(page, "birthday"), _date(page, "deathday")
    return render(
        request,
        "people/person.html",
        {
            "person": person,
            "canonical_url": absolute_url(person.get_absolute_url()),
            "page": page,
            "birthday": birthday,
            "deathday": deathday,
            "age": _age(birthday, deathday),
            "trades": trades[:TRADES_COUNTED],
            "more_at": person_links(
                tmdb_id=person.tmdb_id, imdb_id=(page or {}).get("imdb_id", "")
            ),
            "known_for": department_label(person.known_for_department),
            "sections": sections,
            "shown_trades": {section.key for section in sections},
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
