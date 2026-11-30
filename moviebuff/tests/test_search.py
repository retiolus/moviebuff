"""The one catalogue search: movies and series in a single ranked list.

Unified by default over TMDB's ``/search/multi``; narrowing asks that kind's own endpoint.
"""

import uuid
from unittest.mock import patch

import requests
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse

from fedi.models import FediActivity, FediRemoteActivity, FediRemoteActor
from fedi.utils_actor import ensure_activitypub_identity
from moviebuff.search import SEARCH_RATELIMIT
from moviebuff.tests.tmdb_answers import by_endpoint
from movies.models import Movie
from movies.services import MAX_ALTERNATIVE_TITLES

# Shaped like a TMDB multi-search response: each hit says its kind.
MULTI_RESULTS = [
    {
        "media_type": "movie",
        "id": 550,
        "title": "Fight Club",
        "original_title": "Fight Club",
        "release_date": "1999-10-15",
        "poster_path": "/fight.jpg",
    },
    {
        "media_type": "tv",
        "id": 1396,
        "name": "Breaking Bad",
        "original_name": "Breaking Bad",
        "first_air_date": "2008-01-20",
        "poster_path": "/bb.jpg",
        "overview": "A chemistry teacher turns to crime.",
    },
    {
        "media_type": "movie",
        "id": 194,
        "title": "Amélie",
        "original_title": "Le Fabuleux Destin d'Amélie Poulain",
        "release_date": "2001-04-25",
        "poster_path": "/amelie.jpg",
    },
]

# One request per movie with `credits` and `alternative_titles` folded in (`append_to_response`).
DETAILS = {
    550: {
        "title": "Fight Club",
        "original_title": "Fight Club",
        "credits": {
            "crew": [
                {"job": "Writer", "name": "Jim Uhls"},
                {"job": "Director", "name": "David Fincher"},
            ]
        },
        "alternative_titles": {
            "titles": [
                {"iso_3166_1": "US", "title": "Fight Club"},
                {"iso_3166_1": "DE", "title": "Fight Club - Der Club der Kämpfer"},
                {"iso_3166_1": "BR", "title": "Clube da Luta"},
            ]
        },
    },
    194: {
        "title": "Amélie",
        "original_title": "Le Fabuleux Destin d'Amélie Poulain",
        "credits": {"crew": [{"job": "Director", "name": "Jean-Pierre Jeunet"}]},
        "alternative_titles": {"titles": []},
    },
}


def answer(results):
    """One page of TMDB's answer, shaped as ``/search/*`` sends it."""
    return {"results": list(results), "total_pages": 1, "total_results": len(results)}


class SearchResultsTests(TestCase):
    """A result carries what it takes to tell a title apart, and which kind it is."""

    @classmethod
    def setUpTestData(cls):
        cls.url = reverse("search")

    def search(self, params=None, details=None, side_effect=None, multi=None, **meta):
        with (
            patch("moviebuff.catalogue_search.TMDbConnector") as search_connector,
            patch("movies.services.TMDbConnector") as details_connector,
        ):
            search_connector.return_value.search_page.side_effect = by_endpoint(
                MULTI_RESULTS if multi is None else multi
            )
            lookup = details_connector.return_value.get_movie_details
            if side_effect is not None:
                lookup.side_effect = side_effect
            else:
                lookup.side_effect = lambda tmdb_id, append=None: (details or DETAILS)[tmdb_id]
            response = self.client.get(self.url, {"q": "fight", **(params or {})}, **meta)
        return response, search_connector, lookup

    def setUp(self):
        # Only a member's request may reach out (moviebuff.throttle.may_reach_out).
        self.client.force_login(get_user_model().objects.create_user(username="signed_in_reader"))

    def test_a_movie_result_names_who_directed_it(self):
        response, _, _ = self.search()

        self.assertContains(response, "Directed by David Fincher")
        self.assertContains(response, "Directed by Jean-Pierre Jeunet")

    def test_a_series_result_is_marked_and_links_to_the_tv_page(self):
        response, _, _ = self.search()

        self.assertContains(response, "Breaking Bad")
        self.assertContains(response, reverse("tv_tmdb_redirect", args=[1396]))

    def test_a_movie_result_links_to_the_movie_page(self):
        response, _, _ = self.search()

        self.assertContains(response, reverse("handle_movie_redirect", args=[550]))

    @patch("connectors.tmdb_connector.tmdb")
    def test_titles_tmdb_flags_adult_are_never_listed(self, tmdb):
        flagged = {**MULTI_RESULTS[1], "id": 9, "name": "Breaking Flesh", "adult": True}
        search = tmdb.Search.return_value
        for endpoint, found in (
            ("movie", []),
            ("person", []),
            ("tv", [{**MULTI_RESULTS[1], "adult": False}, flagged]),
        ):
            getattr(search, endpoint).side_effect = lambda found=found, **asked: {
                "results": list(found),
                "total_pages": 1,
                "total_results": len(found),
            }

        response = self.client.get(self.url, {"q": "breaking"})

        self.assertContains(response, "Breaking Bad")
        self.assertNotContains(response, "Breaking Flesh")
        self.assertIs(search.tv.call_args.kwargs["include_adult"], True)

    def test_a_result_shows_the_original_title_when_it_differs(self):
        response, _, _ = self.search()

        self.assertContains(response, "Original title: Le Fabuleux Destin d&#x27;Amélie Poulain")
        self.assertNotContains(response, "Original title: Fight Club")

    def test_a_movie_result_lists_the_names_it_was_sold_under(self):
        response, _, _ = self.search()

        self.assertContains(
            response,
            "Alternative titles: Fight Club - Der Club der Kämpfer, Clube da Luta",
        )

    def test_a_name_the_result_already_shows_is_not_repeated(self):
        response, _, _ = self.search()

        self.assertNotContains(response, "Alternative titles: Fight Club,")

    def test_the_list_of_other_names_is_cut_short(self):
        crowded = {
            550: {
                **DETAILS[550],
                "alternative_titles": {"titles": [{"title": f"Name {i}"} for i in range(30)]},
            },
            194: DETAILS[194],
        }

        response, _, _ = self.search(details=crowded)

        self.assertContains(response, f"Name {MAX_ALTERNATIVE_TITLES - 1}")
        self.assertNotContains(response, f"Name {MAX_ALTERNATIVE_TITLES}")

    def test_a_result_still_lists_when_the_movie_details_are_unreachable(self):
        response, _, _ = self.search(side_effect=requests.Timeout("too slow"))

        self.assertContains(response, "Fight Club")
        self.assertContains(response, "Breaking Bad")
        self.assertNotContains(response, "Directed by")
        self.assertNotContains(response, "Alternative titles")

    def test_the_extras_of_a_movie_are_fetched_once_and_remembered(self):
        self.search()
        _, _, second_lookup = self.search()

        self.assertEqual(second_lookup.call_count, 0)

    def test_a_client_sweeping_words_is_stopped_before_it_spends_the_key(self):
        # The budget is over a minute: a robot working through a word list reaches it in seconds.
        for word in range(SEARCH_RATELIMIT):
            self.search({"q": f"word {word}"})

        response, connector, _ = self.search()

        connector.return_value.search_page.assert_not_called()
        self.assertContains(response, "Too many searches at once")
        self.assertEqual(list(response.context["page_obj"].object_list), [])

    def test_a_reader_searching_is_never_the_one_stopped(self):
        for word in range(SEARCH_RATELIMIT - 1):
            self.search({"q": f"word {word}"})

        response, connector, _ = self.search()

        connector.return_value.search_page.assert_called()
        self.assertContains(response, "Fight Club")

    @override_settings(TRUSTED_PROXIES=["127.0.0.1"])
    def test_a_reader_sweeping_words_stops_only_themselves(self):
        # Behind nginx every request comes from one address: without the forwarded one, the first
        # searcher refuses the rest.
        for word in range(SEARCH_RATELIMIT):
            self.search({"q": f"word {word}"}, HTTP_X_FORWARDED_FOR="203.0.113.7")

        response, connector, _ = self.search(HTTP_X_FORWARDED_FOR="198.51.100.9")

        connector.return_value.search_page.assert_called()
        self.assertContains(response, "Fight Club")

    @override_settings(TRUSTED_PROXIES=["127.0.0.1"])
    def test_a_reader_who_has_spent_it_is_still_the_one_stopped(self):
        for word in range(SEARCH_RATELIMIT):
            self.search({"q": f"word {word}"}, HTTP_X_FORWARDED_FOR="203.0.113.7")

        response, connector, _ = self.search(HTTP_X_FORWARDED_FOR="203.0.113.7")

        connector.return_value.search_page.assert_not_called()
        self.assertContains(response, "Too many searches at once")

    @override_settings(TRUSTED_PROXIES=["127.0.0.1"])
    def test_a_reader_cannot_buy_a_fresh_budget_by_writing_the_header(self):
        # Only what nginx appended is read: an invented address gains nothing.
        for spent in range(SEARCH_RATELIMIT):
            self.search(
                {"q": f"word {spent}"}, HTTP_X_FORWARDED_FOR=f"192.0.2.{spent}, 203.0.113.7"
            )

        response, connector, _ = self.search(HTTP_X_FORWARDED_FOR="192.0.2.99, 203.0.113.7")

        connector.return_value.search_page.assert_not_called()
        self.assertContains(response, "Too many searches at once")

    def test_a_person_hit_is_dropped(self):
        with_person = [*MULTI_RESULTS, {"media_type": "person", "id": 9, "name": "Nobody"}]

        response, _, _ = self.search(multi=with_person)

        self.assertNotContains(response, "Nobody")
        self.assertContains(response, "3 results")

    def test_the_page_offers_the_kind_filter(self):
        response, _, _ = self.search()

        self.assertContains(response, f"{reverse('search')}?q=fight&amp;type=movie")
        self.assertContains(response, f"{reverse('search')}?q=fight&amp;type=tv")

    def test_each_result_wears_its_kind(self):
        response, _, _ = self.search()

        self.assertContains(response, "bi-tv")
        self.assertContains(response, "bi-film")


class SearchFilterTests(TestCase):
    """Unified by default; a kind can be asked for, and then only that kind's endpoint."""

    @classmethod
    def setUpTestData(cls):
        cls.url = reverse("search")

    def connector(self):
        patcher = patch("moviebuff.catalogue_search.TMDbConnector")
        mock = patcher.start()
        self.addCleanup(patcher.stop)
        instance = mock.return_value
        instance.search_page.return_value = answer([])
        return instance

    def endpoints(self, instance):
        return [call.args[0] for call in instance.search_page.call_args_list]

    def setUp(self):
        # Only a member's request may reach out (moviebuff.throttle.may_reach_out).
        self.client.force_login(get_user_model().objects.create_user(username="signed_in_reader"))

    def test_the_default_asks_films_and_series_apart(self):
        """Not the blended endpoint: its people crowd out titles. They are asked apart too."""
        instance = self.connector()
        self.client.get(self.url, {"q": "dune"})
        self.assertEqual(self.endpoints(instance), ["movie", "tv", "person"])

    def test_the_people_filter_asks_only_for_people(self):
        instance = self.connector()
        self.client.get(self.url, {"q": "dune", "type": "person"})
        self.assertEqual(self.endpoints(instance), ["person"])

    def test_the_movies_filter_asks_only_for_movies(self):
        instance = self.connector()
        self.client.get(self.url, {"q": "dune", "type": "movie"})
        self.assertEqual(self.endpoints(instance), ["movie"])

    def test_the_series_filter_asks_only_for_series(self):
        instance = self.connector()
        self.client.get(self.url, {"q": "dune", "type": "tv"})
        self.assertEqual(self.endpoints(instance), ["tv"])

    def test_an_unknown_filter_falls_back_to_unified(self):
        instance = self.connector()
        self.client.get(self.url, {"q": "dune", "type": "bogus"})
        self.assertEqual(self.endpoints(instance), ["movie", "tv", "person"])

    def test_the_narrowed_hits_carry_their_kind(self):
        instance = self.connector()
        instance.search_page.return_value = answer(
            [{"id": 1396, "name": "Breaking Bad", "first_air_date": "2008-01-20"}]
        )
        response = self.client.get(self.url, {"q": "breaking", "type": "tv"})
        self.assertContains(response, reverse("tv_tmdb_redirect", args=[1396]))


class SearchUnavailableTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_a_failing_search_says_so_and_finds_nothing(self):
        with patch("moviebuff.catalogue_search.TMDbConnector") as connector:
            connector.return_value.search_page.side_effect = requests.Timeout("slow")
            response = self.client.get(reverse("search"), {"q": "dune"})
        self.assertContains(response, "Nothing found")


@override_settings(ACTIVITYPUB_DOMAIN="https://example.com", ACTIVITYPUB_ENABLED=True)
class SearchByLinkTests(TestCase):
    """A link in the search box is something to open, not a title to look for."""

    @classmethod
    def setUpTestData(cls):
        cls.url = reverse("search")
        user = get_user_model().objects.create_user("alice", password="pass-for-tests")
        ensure_activitypub_identity(user, expose=True)
        cls.actor = user.fediactor

    def ask(self, query):
        with patch("moviebuff.catalogue_search.TMDbConnector") as connector:
            response = self.client.get(self.url, {"q": query})
        return response, connector

    def our_note(self):
        note_id = f"https://example.com/notes/{uuid.uuid4()}"
        activity_id = f"https://example.com/activities/{uuid.uuid4()}"
        FediActivity.objects.create(
            actor=self.actor,
            ap_id=activity_id,
            type="Create",
            payload={"id": activity_id, "type": "Create", "object": {"id": note_id}},
        )
        return note_id

    def setUp(self):
        # Only a member's request may reach out (moviebuff.throttle.may_reach_out).
        self.client.force_login(get_user_model().objects.create_user(username="signed_in_reader"))

    def test_a_post_written_here_opens_from_its_link(self):
        note_id = self.our_note()

        response, connector = self.ask(note_id)

        self.assertRedirects(
            response, f"/notes/{note_id.rsplit('/', 1)[-1]}", fetch_redirect_response=False
        )
        connector.assert_not_called()

    def test_a_peers_post_opens_at_the_page_this_server_gave_it(self):
        peer = FediRemoteActor.objects.create(
            id="https://peer.example/users/bob",
            username="bob",
            host="peer.example",
            is_moviebuff=True,
        )
        note_id = f"https://peer.example/notes/{uuid.uuid4()}"
        row = FediRemoteActivity.objects.create(
            remote_actor=peer,
            ap_id=f"https://peer.example/act/{uuid.uuid4()}",
            type="Create",
            payload={"type": "Create", "actor": peer.id, "object": {"id": note_id, "type": "Note"}},
        )

        response, _ = self.ask(note_id)

        self.assertRedirects(
            response, reverse("remote_note", args=[row.id]), fetch_redirect_response=False
        )

    def test_a_catalogues_link_opens_the_film_it_names(self):
        movie = Movie.objects.create(tmdb_id=22, title="Pirates", overview="")
        work = "https://neodb.social/movie/0NWnd19YM31Ze9WBXt1m0i"
        document = {
            "id": work,
            "type": "Movie",
            "title": "Pirates",
            "external_resources": [{"url": "https://www.themoviedb.org/movie/22"}],
        }

        with patch("fedi.services.links.fetch_ap_object", return_value=document):
            response, connector = self.ask(work)

        self.assertRedirects(
            response, f"/movies/details/{movie.id}/", fetch_redirect_response=False
        )
        connector.assert_not_called()

    def test_a_link_to_an_account_opens_its_page(self):
        account = {
            "id": "https://peer.example/users/carol",
            "type": "Person",
            "preferredUsername": "carol",
            "inbox": "https://peer.example/users/carol/inbox",
        }

        with (
            patch("fedi.services.links.fetch_ap_object", return_value=account),
            patch("fedi.services.links.fetch_actor", return_value=account),
        ):
            response, _ = self.ask("https://peer.example/@carol")

        self.assertRedirects(
            response,
            reverse("remote_profile", args=["peer.example", "carol"]),
            fetch_redirect_response=False,
        )

    def test_a_link_naming_nothing_here_says_so_without_asking_tmdb(self):
        with patch("fedi.services.links.fetch_ap_object", return_value=None):
            response, connector = self.ask(f"https://peer.example/notes/{uuid.uuid4()}")

        self.assertContains(response, "Nothing here answers that link")
        self.assertNotContains(response, "Check the spelling")
        connector.assert_not_called()

    def test_a_title_is_still_a_title(self):
        with patch("moviebuff.catalogue_search.TMDbConnector") as connector:
            connector.return_value.search_page.return_value = answer([])
            response = self.client.get(self.url, {"q": "https anniversary"})
        self.assertContains(response, "Nothing found")
        connector.return_value.search_page.assert_called()

    def test_a_title_that_looks_like_an_address_is_still_searched_for(self):
        # Reading a query generously may gain a post, never cost a search.
        with patch("moviebuff.catalogue_search.TMDbConnector") as connector:
            connector.return_value.search_page.return_value = answer([])
            response = self.client.get(self.url, {"q": "S.W.A.T."})

        self.assertContains(response, "Nothing found")
        asked = [call.args[:2] for call in connector.return_value.search_page.call_args_list]
        self.assertEqual(asked, [("movie", "S.W.A.T."), ("tv", "S.W.A.T."), ("person", "S.W.A.T.")])
