"""People in the search: the ones the words name above the titles, all of them on a
narrowed search, the first suggestions, and a page here the first time one is opened."""

from unittest.mock import patch

import requests
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from moviebuff.catalogue_search import names_the_person
from moviebuff.tests.tmdb_answers import by_endpoint
from people.models import Person

BRAD = {
    "media_type": "person",
    "id": 287,
    "name": "Brad Pitt",
    "known_for_department": "Acting",
    "profile_path": "/brad.jpg",
    "popularity": 40.0,
    "known_for": [
        {"title": "Fight Club"},
        {"name": "Friends"},
        {"title": "Se7en"},
        {"title": "Troy"},
    ],
}
NAMESAKE = {**BRAD, "id": 9999, "known_for": [{"title": "Bad Dog"}], "popularity": 0.6}
ELSEWHERE = {"media_type": "person", "id": 5, "name": "Bradley Cooper", "popularity": 30.0}
FILM = {"media_type": "movie", "id": 1, "title": "Brad Pitt: A Portrait", "popularity": 2.0}

HITS = [BRAD, NAMESAKE, ELSEWHERE, FILM]


class SearchPeopleTests(TestCase):
    def setUp(self):
        # Only a member's request may reach out (moviebuff.throttle.may_reach_out).
        self.client.force_login(get_user_model().objects.create_user(username="signed_in_reader"))
        cache.clear()
        patcher = patch("moviebuff.catalogue_search.TMDbConnector")
        self.connector = patcher.start().return_value
        self.addCleanup(patcher.stop)
        self.connector.search_page.side_effect = by_endpoint(HITS)
        extras = patch("moviebuff.search._attach_movie_extras")
        extras.start()
        self.addCleanup(extras.stop)

    def search(self, **params):
        return self.client.get(reverse("search"), params)

    def test_the_person_the_words_name_comes_above_the_titles(self):
        response = self.search(q="brad pitt")
        body = response.content.decode()

        self.assertEqual([card["tmdb_id"] for card in response.context["people"]], [287])
        self.assertContains(response, reverse("person_tmdb", args=[287]))
        self.assertContains(response, "Known for Fight Club, Friends, Se7en")
        self.assertLess(body.index("Brad Pitt</a>"), body.index("Brad Pitt: A Portrait"))

    def test_a_name_no_title_answers_says_so_without_saying_nothing_was_found(self):
        self.connector.search_page.side_effect = by_endpoint([BRAD])
        response = self.search(q="brad pitt")

        self.assertContains(response, "No title called")
        self.assertNotContains(response, "Nothing found")
        self.assertNotContains(response, "Check the spelling")

    def test_a_search_narrowed_to_people_lists_everyone_tmdb_finds(self):
        response = self.search(q="brad", type="person")

        listed = [card["tmdb_id"] for card in response.context["page_obj"]]
        self.assertEqual(sorted(listed), [5, 287, 9999])
        self.assertEqual(response.context["people"], [])

    def test_a_narrowed_search_names_nobody_above_its_titles(self):
        self.assertEqual(self.search(q="brad pitt", type="movie").context["people"], [])

    def test_the_first_suggestion_is_the_person_typed_halfway(self):
        response = self.client.get(reverse("search_suggest"), {"q": "brad pi"})
        first = response.context["suggestions"][0]

        self.assertEqual((first["kind"], first["tmdb_id"]), ("person", 287))
        self.assertContains(response, reverse("person_tmdb", args=[287]))

    def test_people_and_titles_cost_one_search(self):
        with patch("moviebuff.search.may_search", return_value=True) as may:
            self.search(q="brad pitt")
        may.assert_called_once()


class NamesThePersonTests(SimpleTestCase):
    def test_every_word_must_begin_a_word_of_the_name(self):
        self.assertTrue(names_the_person({"name": "Brad Pitt"}, "brad pi"))
        self.assertTrue(names_the_person({"name": "Agnès Varda"}, "agnes"))
        self.assertFalse(names_the_person({"name": "Brad Pitt"}, "fight club"))
        self.assertFalse(names_the_person({"name": "Brad Pitt"}, ""))


AGNES = {"name": "Agnès Varda", "known_for_department": "Directing", "combined_credits": {}}


class OpeningSomebodyFoundOnTmdbTests(TestCase):
    def setUp(self):
        # Only a member's request may reach out (moviebuff.throttle.may_reach_out).
        self.client.force_login(get_user_model().objects.create_user(username="signed_in_reader"))
        cache.clear()
        patcher = patch("people.filmography.TMDbConnector")
        self.connector = patcher.start().return_value
        self.addCleanup(patcher.stop)
        self.connector.get_person.return_value = AGNES

    def open(self, tmdb_id):
        return self.client.get(reverse("person_tmdb", args=[tmdb_id]))

    def test_somebody_new_gets_a_page_here(self):
        response = self.open(6817)
        person = Person.objects.get(tmdb_id=6817)

        self.assertRedirects(response, person.get_absolute_url(), fetch_redirect_response=False)
        self.assertEqual(person.name, "Agnès Varda")
        self.assertEqual(person.known_for_department, "Directing")
        # Read once, and kept: the page it leads to asks TMDB nothing more.
        self.client.get(person.get_absolute_url())
        self.connector.get_person.assert_called_once()

    def test_somebody_already_here_costs_no_call(self):
        person = Person.objects.create(tmdb_id=6817, name="Agnès Varda")
        response = self.open(6817)

        self.assertRedirects(response, person.get_absolute_url(), fetch_redirect_response=False)
        self.connector.get_person.assert_not_called()

    def test_nobody_tmdb_knows_is_not_found(self):
        self.connector.get_person.side_effect = requests.HTTPError("404")
        self.assertEqual(self.open(1).status_code, 404)
        self.assertFalse(Person.objects.exists())

    def test_past_the_search_budget_nobody_new_is_read(self):
        with patch("moviebuff.search.may_search", return_value=False):
            response = self.open(6817)
        self.assertEqual(response.status_code, 429)
        self.connector.get_person.assert_not_called()
