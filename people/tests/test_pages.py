"""A person's own page."""

from datetime import date
from unittest.mock import Mock, patch

import requests
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone

from movies.models import Movie, Watched
from people.filmography import PAGE_CACHE_KEY, WORKS_SHOWN
from people.models import Person

BEN_STILLER = {
    "name": "Ben Stiller",
    "profile_path": "/ben.jpg",
    "known_for_department": "Acting",
    "biography": "",
    "birthday": "1965-11-30",
    "place_of_birth": "New York City",
    "imdb_id": "nm0001774",
    "translations": {
        "translations": [{"iso_639_1": "en", "iso_3166_1": "US", "data": {"biography": "Born."}}]
    },
    "combined_credits": {
        "cast": [
            {
                "media_type": "movie",
                "id": 9522,
                "title": "Zoolander",
                "release_date": "2001-09-28",
                "character": "Derek Zoolander",
                "poster_path": "/z.jpg",
                "genre_ids": [35],
                "vote_count": 5000,
                "vote_average": 6.3,
            },
            {
                "media_type": "tv",
                "id": 95396,
                "name": "Severance",
                "first_air_date": "2022-02-17",
                "character": "Kier Eagan (voice)",
                "genre_ids": [18, 9648],
                "vote_count": 3000,
                "vote_average": 8.4,
            },
            {
                "media_type": "movie",
                "id": 1,
                "title": "A Rumour",
                "release_date": "",
                "character": "Someone",
            },
            {
                "media_type": "movie",
                "id": 2,
                "title": "Making Of",
                "release_date": "2005-01-01",
                "character": "Self",
            },
            {
                "media_type": "tv",
                "id": 3,
                "name": "Late Night",
                "genre_ids": [10767],
                "character": "Guest",
            },
        ],
        "crew": [
            {
                "media_type": "tv",
                "id": 95396,
                "name": "Severance",
                "first_air_date": "2022-02-17",
                "department": "Directing",
                "job": "Director",
                "genre_ids": [18, 9648],
            },
            {
                "media_type": "tv",
                "id": 95396,
                "name": "Severance",
                "first_air_date": "2022-02-17",
                "department": "Production",
                "job": "Executive Producer",
                "genre_ids": [18, 9648],
            },
        ],
    },
}


class PersonPageTests(TestCase):
    def setUp(self):
        cache.clear()
        self.person = Person.objects.create(tmdb_id=7399, name="Ben Stiler")
        self.connector = Mock()
        self.connector.get_person.return_value = BEN_STILLER
        patcher = patch("people.filmography.TMDbConnector", return_value=self.connector)
        patcher.start()
        self.addCleanup(patcher.stop)

    def page(self):
        return self.client.get(self.person.get_absolute_url())

    def test_the_page_reads_the_person_and_their_filmography(self):
        response = self.page()
        body = response.content.decode()

        self.assertContains(response, "Ben Stiller")
        self.assertContains(response, "Derek Zoolander")
        # No biography in the language asked: the English one stands in.
        self.assertContains(response, "Born.")
        self.assertEqual(Person.objects.get(pk=self.person.pk).name, "Ben Stiller")
        # Talk shows are left out, appearances kept apart and last, and a title
        # with no date comes after every dated one.
        self.assertNotIn("Late Night", body)
        self.assertLess(body.index("Zoolander"), body.index("A Rumour"))
        self.assertLess(body.index("Directing"), body.index("Appearances"))
        self.assertLess(body.index("A Rumour"), body.index("Appearances"))

    def test_a_title_he_did_two_jobs_on_is_in_each_section_once(self):
        body = self.page().content.decode()
        self.assertEqual(body.count('data-item-key="tv-tmdb-95396"'), 3)

    def test_the_page_is_read_once_a_day_per_language(self):
        self.page()
        self.page()
        self.connector.get_person.assert_called_once()
        self.assertIsNotNone(cache.get(PAGE_CACHE_KEY.format(tmdb_id=7399, language="en")))

    def test_tmdb_out_of_reach_still_shows_the_person(self):
        self.connector.get_person.side_effect = requests.ConnectionError
        response = self.page()
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "could not be read just now")

    def test_past_the_search_budget_the_filmography_is_not_read(self):
        with patch("people.views.may_search", return_value=False):
            response = self.page()
        self.connector.get_person.assert_not_called()
        self.assertContains(response, "could not be read just now")

    def test_what_the_reader_has_seen_is_marked_and_counted(self):
        user = get_user_model().objects.create_user(username="alice", password="pwd")
        zoolander = Movie.objects.create(tmdb_id=9522, title="Zoolander", overview="")
        Watched.objects.create(user=user, movie=zoolander, watched_date=timezone.now())
        self.client.force_login(user)

        response = self.page()
        self.assertContains(response, '1<span class="person-stat-of">/4</span>')
        body = response.content.decode()
        card = body.split('data-item-key="movie-tmdb-9522"', 1)[1].split("data-item-key", 1)[0]
        self.assertIn("state-badge state-watched", card)
        self.assertEqual(body.count("state-badge state-watched"), 1)

    def test_a_long_section_folds_what_is_past_the_first_screenful(self):
        many = [
            {
                "media_type": "movie",
                "id": 1000 + i,
                "title": f"Film {i}",
                "release_date": f"{1950 + i}-01-01",
                "character": "Part",
            }
            for i in range(WORKS_SHOWN + 3)
        ]
        self.connector.get_person.return_value = {
            **BEN_STILLER,
            "combined_credits": {"cast": many, "crew": []},
        }
        self.assertContains(self.page(), "Show all (27)")

    def test_the_head_of_the_page_says_who_this_is_and_what_they_did(self):
        with patch("people.views.timezone.localdate", return_value=date(2026, 11, 10)):
            response = self.page()

        self.assertContains(response, "60 years old")
        self.assertContains(response, 'href="https://www.imdb.com/name/nm0001774/"')
        self.assertContains(response, 'href="https://www.themoviedb.org/person/7399"')
        trades = [(key, count) for key, _label, count in response.context["trades"]]
        self.assertEqual(trades, [("Acting", 3), ("Directing", 1), ("Production", 1)])
        self.assertContains(response, 'href="#works-acting"')

    def test_somebody_who_died_is_given_the_age_they_died_at(self):
        self.connector.get_person.return_value = {**BEN_STILLER, "deathday": "2019-03-29"}
        self.assertContains(self.page(), "aged 53")

    def test_somebody_who_died_with_no_known_birthday_still_has_a_page(self):
        self.connector.get_person.return_value = {
            **BEN_STILLER,
            "birthday": None,
            "deathday": "1931-01-01",
        }
        response = self.page()
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Died Jan. 1, 1931")

    def test_a_person_tmdb_cannot_serve_is_not_asked_again_at_once(self):
        self.connector.get_person.side_effect = requests.ConnectionError
        self.page()
        self.page()
        self.connector.get_person.assert_called_once()

    def test_a_long_biography_opens_on_its_head(self):
        life = " ".join(["word"] * 200)
        self.connector.get_person.return_value = {**BEN_STILLER, "biography": life}
        response = self.page()

        self.assertContains(response, "Read more")
        self.assertContains(response, "word …")

    def test_a_short_biography_is_shown_whole(self):
        self.connector.get_person.return_value = {**BEN_STILLER, "biography": "One.\n\nTwo."}
        self.assertNotContains(self.page(), "Read more")
