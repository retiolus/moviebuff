"""What the catalogue's TMDB reads leave behind of who made a title."""

from unittest.mock import Mock, patch

import requests
from django.core.cache import cache
from django.db import IntegrityError
from django.test import TestCase

from movies.models import Movie
from movies.services import refresh_movie
from people.models import Credit, Person
from people.services import MAX_CAST, MAX_CREW, store_movie_credits
from tv.models import TvEpisode, TvSeason, TvShow
from tv.services.catalogue import ensure_season, ensure_show


def a_person(tmdb_id, name, **more):
    return {"id": tmdb_id, "name": name, **more}


FIGHT_CLUB = {
    "title": "Fight Club",
    "credits": {
        "cast": [
            a_person(819, "Edward Norton", character="Narrator", order=0, profile_path="/n.jpg"),
            a_person(287, "Brad Pitt", character="Tyler Durden", order=1),
            # Billed twice, for two parts: one actor all the same.
            a_person(819, "Edward Norton", character="Jack", order=7),
            {"name": "Nobody TMDB can point at", "character": "Extra"},
        ],
        "crew": [
            a_person(7467, "David Fincher", job="Director", department="Directing"),
            a_person(7467, "David Fincher", job="Director", department="Directing"),
            a_person(7468, "Chuck Palahniuk", job="Novel", department="Writing"),
            a_person(7469, "Jim Uhls", job="Screenplay", department="Writing"),
        ],
    },
}


def read_film(movie, payload):
    connector = Mock()
    connector.get_movie_details.return_value = payload
    return refresh_movie(movie, connector=connector, force=True)


class FilmCreditsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.movie = Movie.objects.create(tmdb_id=550, title="Fight Club", overview="")
        cache.clear()

    def credits(self, **filters):
        return Credit.objects.filter(movie=self.movie, **filters).select_related("person")

    def test_a_film_read_from_tmdb_keeps_its_cast_and_crew(self):
        read_film(self.movie, FIGHT_CLUB)

        cast = list(self.credits(role=Credit.Role.CAST).order_by("order"))
        self.assertEqual([c.person.name for c in cast], ["Edward Norton", "Brad Pitt"])
        self.assertEqual(cast[0].character, "Narrator / Jack")
        self.assertEqual(cast[0].person.tmdb_profile_path, "/n.jpg")
        self.assertEqual(
            sorted(self.credits(role=Credit.Role.CREW).values_list("job", flat=True)),
            ["Director", "Novel", "Screenplay"],
        )

    def test_an_answer_without_credits_keeps_the_ones_stored(self):
        read_film(self.movie, FIGHT_CLUB)
        read_film(self.movie, {"title": "Fight Club"})

        self.assertEqual(self.credits().count(), 5)

    def test_a_later_read_replaces_the_credits_whole(self):
        read_film(self.movie, FIGHT_CLUB)
        later = {
            "title": "Fight Club",
            "credits": {"cast": [a_person(819, "Ed Norton", character="Narrator", order=0)]},
        }
        read_film(self.movie, later)

        self.assertEqual(list(self.credits().values_list("person__name", flat=True)), ["Ed Norton"])
        # The people stay: they are credited elsewhere, or will be.
        self.assertTrue(Person.objects.filter(tmdb_id=287).exists())

    def test_an_answer_that_does_not_say_what_a_person_is_known_for_keeps_it(self):
        Person.objects.create(tmdb_id=7467, name="David Fincher", known_for_department="Directing")
        read_film(self.movie, FIGHT_CLUB)

        self.assertEqual(Person.objects.get(tmdb_id=7467).known_for_department, "Directing")

    def test_reading_the_same_credits_again_writes_nothing(self):
        read_film(self.movie, FIGHT_CLUB)
        before = list(self.credits().values_list("pk", flat=True))
        with self.assertNumQueries(1):
            store_movie_credits(self.movie, FIGHT_CLUB)
        self.assertEqual(list(self.credits().values_list("pk", flat=True)), before)

    def test_a_film_merged_away_meanwhile_is_left_alone(self):
        gone = Movie.objects.create(tmdb_id=551, title="Gone", overview="")
        Movie.objects.filter(pk=gone.pk).delete()
        store_movie_credits(gone, FIGHT_CLUB)
        self.assertFalse(Credit.objects.exists())

    def test_numbers_tmdb_gets_wrong_are_not_stored(self):
        odd = {
            "title": "x",
            "credits": {"cast": [a_person(1, "Somebody", character="X", order=-3)]},
        }
        read_film(self.movie, odd)
        self.assertEqual(self.credits().get().order, 0)

    def test_credits_that_cannot_be_written_do_not_break_the_page(self):
        with patch("people.receivers.store_movie_credits", side_effect=IntegrityError):
            self.assertEqual(read_film(self.movie, FIGHT_CLUB).title, "Fight Club")
        with (
            patch("people.receivers.store_movie_credits", side_effect=IntegrityError),
            patch("movies.views.refresh_movie", side_effect=lambda m: read_film(m, FIGHT_CLUB)),
        ):
            response = self.client.get(self.movie.get_absolute_url())
        self.assertEqual(response.status_code, 200)

    def test_an_existing_person_is_only_written_when_their_name_or_portrait_changed(self):
        read_film(self.movie, FIGHT_CLUB)
        stamp = Person.objects.get(tmdb_id=287).updated_at
        later = {
            "title": "Fight Club",
            "credits": {
                "cast": [
                    a_person(287, "Brad Pitt", character="Tyler", order=0),
                    a_person(
                        819, "Edward Norton", character="Narrator", order=1, profile_path="/new.jpg"
                    ),
                ]
            },
        }
        read_film(self.movie, later)

        self.assertEqual(Person.objects.get(tmdb_id=287).updated_at, stamp)
        self.assertEqual(Person.objects.get(tmdb_id=819).tmdb_profile_path, "/new.jpg")

    def test_a_long_crew_keeps_the_crafts_a_page_names(self):
        grips = [
            a_person(10_000 + i, f"Grip {i}", job="Grip", department="Crew")
            for i in range(MAX_CREW + 50)
        ]
        director = a_person(7467, "David Fincher", job="Director", department="Directing")
        cast = [a_person(20_000 + i, f"Actor {i}", order=i) for i in range(MAX_CAST + 10)]
        read_film(self.movie, {"title": "x", "credits": {"cast": cast, "crew": [*grips, director]}})

        self.assertEqual(self.credits(role=Credit.Role.CREW).count(), MAX_CREW)
        self.assertTrue(self.credits(job="Director").exists())
        self.assertEqual(self.credits(role=Credit.Role.CAST).count(), MAX_CAST)


SEVERANCE = {
    "id": 95396,
    "name": "Severance",
    "created_by": [a_person(1, "Dan Erickson")],
    "seasons": [{"season_number": 1, "name": "Season 1", "episode_count": 2}],
    "aggregate_credits": {
        "cast": [
            a_person(
                3,
                "A Voice",
                order=0,
                total_episode_count=1,
                roles=[{"character": "Narrator", "episode_count": 1}],
            ),
            a_person(
                2,
                "Adam Scott",
                order=1,
                total_episode_count=19,
                roles=[
                    {"character": "Mark S.", "episode_count": 19},
                    {"character": "Mark Scout", "episode_count": 2},
                ],
            ),
        ],
        "crew": [
            a_person(
                4,
                "Ben Stiller",
                department="Directing",
                jobs=[{"job": "Director", "episode_count": 6}],
            ),
            a_person(
                4,
                "Ben Stiller",
                department="Production",
                jobs=[{"job": "Executive Producer", "episode_count": 19}],
            ),
        ],
    },
}

SEASON_ONE = {
    "season_number": 1,
    "name": "Season 1",
    "aggregate_credits": {
        "cast": [a_person(2, "Adam Scott", total_episode_count=2, roles=[])],
        "crew": [],
    },
    "episodes": [
        {
            "id": 1,
            "episode_number": 1,
            "name": "Good News About Hell",
            "crew": [a_person(4, "Ben Stiller", job="Director", department="Directing")],
            "guest_stars": [a_person(5, "Yul Vazquez", character="Petey", order=0)],
        },
        {"id": 2, "episode_number": 2, "name": "Half Loop"},
    ],
}


def a_tv_connector():
    connector = Mock()
    connector.get_tv_details.return_value = SEVERANCE
    connector.get_tv_season_details.return_value = SEASON_ONE
    return connector


class SeriesCreditsTests(TestCase):
    def test_a_series_keeps_who_created_it_and_who_carried_it(self):
        show = ensure_show(95396, connector=a_tv_connector())

        credits = Credit.objects.filter(show=show)
        self.assertEqual(
            credits.get(role=Credit.Role.CREATOR).person.name,
            "Dan Erickson",
        )
        cast = list(credits.filter(role=Credit.Role.CAST).order_by("order"))
        adam = next(c for c in cast if c.person.name == "Adam Scott")
        self.assertEqual(adam.character, "Mark S. / Mark Scout")
        self.assertEqual(adam.episode_count, 19)
        # Whoever is in most episodes leads, whatever TMDB's own order says.
        self.assertEqual(cast[0].person.name, "Adam Scott")
        self.assertEqual(
            dict(credits.filter(role=Credit.Role.CREW).values_list("job", "episode_count")),
            {"Director": 6, "Executive Producer": 19},
        )

    def test_a_season_read_files_its_own_credits_and_each_episodes(self):
        connector = a_tv_connector()
        show = ensure_show(95396, connector=connector)
        season = ensure_season(show, 1, connector=connector)

        self.assertTrue(season.credits_read)
        self.assertTrue(Credit.objects.filter(season=season, person__name="Adam Scott").exists())
        first = TvEpisode.objects.get(season=season, episode_number=1)
        self.assertEqual(
            sorted(Credit.objects.filter(episode=first).values_list("role", "person__name")),
            [("crew", "Ben Stiller"), ("guest", "Yul Vazquez")],
        )

    def test_an_episode_listed_without_its_crew_keeps_what_it_had(self):
        connector = a_tv_connector()
        show = ensure_show(95396, connector=connector)
        season = ensure_season(show, 1, connector=connector)
        second = TvEpisode.objects.get(season=season, episode_number=2)
        Credit.objects.create(
            episode=second,
            person=Person.objects.get(tmdb_id=4),
            role=Credit.Role.CREW,
            job="Director",
        )
        TvSeason.objects.filter(pk=season.pk).update(credits_read=False)
        ensure_season(show, 1, connector=connector)

        self.assertTrue(Credit.objects.filter(episode=second).exists())

    def test_a_person_listed_twice_in_a_series_cast_is_kept_once(self):
        twice = SEVERANCE["aggregate_credits"]["cast"][1]
        payload = {
            **SEVERANCE,
            "aggregate_credits": {"cast": [twice, twice], "crew": []},
        }
        connector = a_tv_connector()
        connector.get_tv_details.return_value = payload
        show = ensure_show(95396, connector=connector)

        self.assertEqual(Credit.objects.filter(show=show, role=Credit.Role.CAST).count(), 1)

    def test_a_season_tmdb_no_longer_serves_is_asked_once_a_day(self):
        cache.clear()
        connector = a_tv_connector()
        show = ensure_show(95396, connector=connector)
        ensure_season(show, 1, connector=connector)
        TvSeason.objects.filter(show=show, season_number=1).update(credits_read=False)
        connector.get_tv_season_details.side_effect = requests.HTTPError("404")
        connector.get_tv_season_details.reset_mock()

        ensure_season(show, 1, connector=connector)
        ensure_season(show, 1, connector=connector)
        self.assertEqual(connector.get_tv_season_details.call_count, 1)

    def test_a_season_read_before_credits_were_kept_is_read_once_more(self):
        connector = a_tv_connector()
        show = ensure_show(95396, connector=connector)
        ensure_season(show, 1, connector=connector)
        TvSeason.objects.filter(show=show, season_number=1).update(credits_read=False)
        connector.get_tv_season_details.reset_mock()

        ensure_season(show, 1, connector=connector)
        self.assertTrue(connector.get_tv_season_details.called)
        connector.get_tv_season_details.reset_mock()

        ensure_season(show, 1, connector=connector)
        connector.get_tv_season_details.assert_not_called()

    def test_a_series_leaving_the_catalogue_takes_its_credits(self):
        show = ensure_show(95396, connector=a_tv_connector())
        TvShow.objects.filter(pk=show.pk).delete()

        self.assertFalse(Credit.objects.exists())
        self.assertTrue(Person.objects.filter(tmdb_id=1).exists())
