"""Credits on a title's page, and a person's own page."""

from datetime import date
from unittest.mock import Mock, patch

import requests
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from movies.models import Movie, Watched
from people.filmography import PAGE_CACHE_KEY, WORKS_SHOWN
from people.models import Credit, Person
from tv.models import TvEpisode, TvSeason, TvShow


def credit(person, role=Credit.Role.CREW, **fields):
    return Credit.objects.create(person=person, role=role, **fields)


class CreditsOnTitlePagesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.movie = Movie.objects.create(title="Fight Club", overview="")
        cls.fincher = Person.objects.create(tmdb_id=7467, name="David Fincher")
        cls.norton = Person.objects.create(tmdb_id=819, name="Edward Norton")
        cls.palahniuk = Person.objects.create(tmdb_id=7468, name="Chuck Palahniuk")
        cls.uhls = Person.objects.create(tmdb_id=7469, name="Jim Uhls")
        credit(cls.fincher, movie=cls.movie, job="Director", department="Directing")
        credit(cls.norton, Credit.Role.CAST, movie=cls.movie, character="Narrator")
        credit(cls.palahniuk, movie=cls.movie, job="Novel", department="Writing", order=1)
        credit(cls.uhls, movie=cls.movie, job="Screenplay", department="Writing", order=2)

        cls.show = TvShow.objects.create(title="Severance")
        cls.season = TvSeason.objects.create(show=cls.show, season_number=1, credits_read=True)
        cls.episode = TvEpisode.objects.create(season=cls.season, episode_number=1)
        credit(
            Person.objects.create(tmdb_id=1, name="Dan Erickson"),
            Credit.Role.CREATOR,
            show=cls.show,
            job="Creator",
            department="Creator",
        )
        credit(cls.norton, Credit.Role.CAST, show=cls.show, character="Mark", episode_count=19)
        for number in range(8):
            writer = Person.objects.create(tmdb_id=100 + number, name=f"Writer {number}")
            credit(writer, show=cls.show, job="Writer", department="Writing", episode_count=1)
        credit(cls.norton, Credit.Role.GUEST, episode=cls.episode, character="Petey")

    def page(self, url):
        with patch("movies.views.refresh_movie"), patch("tv.views.ensure_show"):
            return self.client.get(url)

    def test_a_film_says_who_directed_it_under_its_title_and_links_to_them(self):
        response = self.page(self.movie.get_absolute_url())
        self.assertContains(response, "Directed by")
        self.assertContains(response, f'href="{self.fincher.get_absolute_url()}"')
        self.assertContains(response, "Narrator")
        # Said under the title, so not said again among the crafts.
        self.assertNotContains(response, 'data-craft="directing"')

    def test_writing_credits_say_which_job_each_name_did(self):
        response = self.page(self.movie.get_absolute_url())
        self.assertContains(response, 'Chuck Palahniuk</a> <span class="credits-aside">(Novel)')
        self.assertContains(response, 'Jim Uhls</a> <span class="credits-aside">(Screenplay)')

    def test_a_series_says_who_created_it_and_how_many_episodes_each_was_in(self):
        response = self.page(self.show.get_absolute_url())
        self.assertContains(response, "Created by")
        self.assertContains(response, "Dan Erickson")
        self.assertContains(response, "19 episodes")
        self.assertContains(response, "and 5 more")

    def test_a_season_has_no_byline(self):
        response = self.page(self.season.get_absolute_url())
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "credits-byline")

    def test_an_episode_names_its_guests(self):
        response = self.page(self.episode.get_absolute_url())
        self.assertContains(response, "Guest stars")
        self.assertContains(response, "Petey")

    def test_an_episode_shows_its_season_cast_before_its_guests(self):
        regular = Person.objects.create(tmdb_id=2, name="Adam Scott")
        credit(regular, Credit.Role.CAST, season=self.season, character="Mark S.")
        body = self.page(self.episode.get_absolute_url()).content.decode()

        self.assertLess(body.index("Season cast"), body.index("Guest stars"))
        self.assertLess(body.index("Mark S."), body.index("Petey"))

    def test_a_film_credited_with_its_director_alone_has_no_empty_section(self):
        lone = Movie.objects.create(title="Stub", overview="")
        credit(self.fincher, movie=lone, job="Director", department="Directing")
        response = self.page(lone.get_absolute_url())

        self.assertContains(response, "Directed by")
        self.assertNotContains(response, "Cast and crew")

    def test_a_title_page_reads_its_credits_in_one_query(self):
        from people.selectors import credits_of

        with self.assertNumQueries(1):
            credits_of(self.movie)
        with self.assertNumQueries(2):
            credits_of(self.episode)

    def test_a_page_shows_the_head_of_a_long_cast_and_links_to_the_rest(self):
        for number in range(15):
            actor = Person.objects.create(tmdb_id=500 + number, name=f"Actor {number}")
            credit(actor, Credit.Role.CAST, movie=self.movie, order=number + 1)
        response = self.page(self.movie.get_absolute_url())
        full = reverse("subject_credits", args=["movie", self.movie.pk])

        self.assertContains(response, "Actor 10")
        self.assertNotContains(response, "Actor 11")
        self.assertContains(response, "+4")
        self.assertContains(response, f'href="{full}"', count=2)

    def test_the_full_credits_name_everyone_on_the_title(self):
        for number in range(15):
            actor = Person.objects.create(tmdb_id=500 + number, name=f"Actor {number}")
            credit(actor, Credit.Role.CAST, movie=self.movie, order=number + 1)
        response = self.client.get(reverse("subject_credits", args=["movie", self.movie.pk]))

        self.assertContains(response, "Cast and crew of Fight Club")
        self.assertContains(response, "Actor 14")
        self.assertContains(response, "Novel")
        self.assertContains(response, "David Fincher")

    def test_an_episode_s_full_credits_lead_back_through_its_series_and_season(self):
        response = self.client.get(reverse("subject_credits", args=["episode", self.episode.pk]))

        self.assertContains(response, f'href="{self.show.get_absolute_url()}"')
        self.assertContains(response, f'href="{self.season.get_absolute_url()}"')
        self.assertContains(response, "Petey")

    def test_full_credits_of_something_that_is_not_a_title_are_not_found(self):
        response = self.client.get(reverse("subject_credits", args=["person", 1]))
        self.assertEqual(response.status_code, 404)

    def test_an_episode_whose_season_was_read_before_credits_reads_it_again(self):
        TvShow.objects.filter(pk=self.show.pk).update(tmdb_id=95396)
        TvSeason.objects.filter(pk=self.season.pk).update(credits_read=False)
        self.client.force_login(get_user_model().objects.create_user(username="alice"))
        with patch("tv.views.ensure_season") as ensure:
            self.client.get(self.episode.get_absolute_url())
        ensure.assert_called_once()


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
    @classmethod
    def setUpTestData(cls):
        cls.person = Person.objects.create(tmdb_id=7399, name="Ben Stiler")

    def setUp(self):
        # Only a member's request may reach out (moviebuff.throttle.may_reach_out).
        self.client.force_login(get_user_model().objects.create_user(username="signed_in_reader"))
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
        self.assertContains(response, f'data-copy-link="{self.person.get_absolute_url()}"')
        # Talk shows are left out, appearances last, undated titles after dated ones.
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

    def keys(self, response):
        return [card["key"] for section in response.context["sections"] for card in section.works]

    def test_a_filmography_opens_on_what_somebody_is_best_known_for(self):
        response = self.page()
        acting = response.context["sections"][0]

        self.assertEqual(response.context["shelf"]["sort"], "known")
        self.assertEqual(
            [card["title"] for card in acting.works], ["Zoolander", "Severance", "A Rumour"]
        )

    def test_it_is_narrowed_and_ordered_the_way_a_shelf_is(self):
        response = self.client.get(
            self.person.get_absolute_url(), {"kind": "tv", "genre": "Drama", "sort": "title"}
        )

        self.assertEqual(self.keys(response), ["tv-tmdb-95396"] * 3)
        self.assertContains(response, '<option value="Drama" selected>')

    def test_by_decade_and_upwards(self):
        response = self.client.get(
            self.person.get_absolute_url(), {"decade": "2000", "sort": "released", "order": "asc"}
        )

        self.assertEqual(self.keys(response), ["movie-tmdb-9522", "movie-tmdb-2"])

    def test_narrowed_to_nothing_it_says_so_and_offers_the_way_back(self):
        response = self.client.get(self.person.get_absolute_url(), {"genre": "Western"})
        # A genre the filmography does not hold is answered with all of it.
        self.assertEqual(len(self.keys(response)), 6)

        # A decade and a genre the filmography holds, but never together.
        response = self.client.get(
            self.person.get_absolute_url(), {"decade": "2020", "genre": "Comedy"}
        )
        self.assertContains(response, "Nothing in this filmography matches.")

    def test_a_reader_may_order_it_by_their_own_grade(self):
        user = get_user_model().objects.create_user(username="alice", password="pwd")
        zoolander = Movie.objects.create(tmdb_id=9522, title="Zoolander", overview="")
        Watched.objects.create(user=user, movie=zoolander, watched_date=timezone.now(), rating=2)
        self.client.logout()
        self.assertNotIn("rating", [o["key"] for o in self.page().context["shelf"]["options"]])
        self.client.force_login(user)

        response = self.client.get(self.person.get_absolute_url(), {"sort": "rating"})
        self.assertContains(response, "Your rating")
        self.assertEqual(self.keys(response)[0], "movie-tmdb-9522")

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

    def test_a_trade_narrowed_off_the_page_is_not_linked(self):
        response = self.client.get(self.person.get_absolute_url(), {"kind": "movie"})
        self.assertNotContains(response, 'href="#works-directing"')
        self.assertContains(response, 'href="#works-acting"')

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
