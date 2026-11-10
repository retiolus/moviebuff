"""Who made a title, as the document a catalogue peer fetches names them.

NeoDB copies ``director``, ``playwright`` and ``actor`` off the document behind
an entry's tag, as lists of plain names checked against a list-of-strings
schema; anything richer fails the reading of the whole document. What goes into
each list is what its own TMDB reader would have put there.
"""

from django.test import TestCase, override_settings

from fedi.services.credits import credit_names
from fedi.services.movies import movie_ap_object
from fedi.services.tv import tv_ap_object
from movies.models import Movie
from people.models import Credit, Person
from tv.models import TvEpisode, TvSeason, TvShow


def credit(subject_field, subject, name, role=Credit.Role.CREW, **fields):
    person, _ = Person.objects.get_or_create(name=name)
    return Credit.objects.create(person=person, role=role, **{subject_field: subject}, **fields)


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class FilmCreditsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.movie = Movie.objects.create(tmdb_id=1398, title="Stalker")
        credit("movie", cls.movie, "Andrei Tarkovsky", job="Director", order=0)
        credit("movie", cls.movie, "Arkady Strugatsky", job="Screenplay", order=1)
        credit("movie", cls.movie, "Arkady Strugatsky", job="Story", order=2)
        credit("movie", cls.movie, "Boris Strugatsky", job="Writer", order=3)
        credit("movie", cls.movie, "Eduard Artemyev", job="Original Music Composer", order=4)
        for order, name in enumerate(f"Actor {n:02d}" for n in range(12)):
            # Created out of billing order, so the document has to sort them.
            credit("movie", cls.movie, name, role=Credit.Role.CAST, order=11 - order)

    def test_a_film_names_its_director_and_writers_once_each(self):
        obj = movie_ap_object(self.movie)

        self.assertEqual(obj["director"], ["Andrei Tarkovsky"])
        self.assertEqual(obj["playwright"], ["Arkady Strugatsky", "Boris Strugatsky"])

    def test_a_film_names_its_ten_lead_actors_in_billing_order(self):
        obj = movie_ap_object(self.movie)

        self.assertEqual(obj["actor"], [f"Actor {n:02d}" for n in range(11, 1, -1)])

    def test_every_name_is_a_plain_string(self):
        obj = movie_ap_object(self.movie)

        for field in ("director", "playwright", "actor"):
            self.assertTrue(all(isinstance(name, str) for name in obj[field]), field)

    def test_the_document_declares_the_terms_it_uses(self):
        terms = movie_ap_object(self.movie)["@context"][1]

        for field in ("director", "playwright", "actor"):
            self.assertIn(field, terms)

    def test_the_document_served_to_a_peer_carries_the_people(self):
        response = self.client.get(
            f"/movies/details/{self.movie.id}/", HTTP_ACCEPT="application/activity+json"
        )

        self.assertEqual(response.json()["director"], ["Andrei Tarkovsky"])

    def test_the_credits_are_read_in_one_query(self):
        with self.assertNumQueries(1):
            credit_names(self.movie)

    def test_a_film_nobody_is_credited_on_carries_no_empty_list(self):
        obj = movie_ap_object(Movie.objects.create(tmdb_id=2, title="Uncredited"))

        for field in ("director", "playwright", "actor"):
            self.assertNotIn(field, obj)


@override_settings(ACTIVITYPUB_DOMAIN="https://example.com")
class SeriesCreditsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.show = TvShow.objects.create(tmdb_id=1396, title="Breaking Bad")
        cls.season = TvSeason.objects.create(show=cls.show, season_number=1, episode_count=7)
        cls.episode = TvEpisode.objects.create(season=cls.season, episode_number=1)
        credit("show", cls.show, "Vince Gilligan", role=Credit.Role.CREATOR, job="Creator")
        credit("show", cls.show, "Adam Bernstein", job="Director", episode_count=2, order=0)
        credit("show", cls.show, "Michelle MacLaren", job="Director", episode_count=11, order=1)
        credit("show", cls.show, "Bryan Cranston", role=Credit.Role.CAST, episode_count=62)
        credit("season", cls.season, "Adam Bernstein", job="Director", episode_count=2, order=0)
        credit("season", cls.season, "Bronwen Hughes", job="Director", episode_count=1, order=1)
        credit("season", cls.season, "Bryan Cranston", role=Credit.Role.CAST)
        credit("episode", cls.episode, "Vince Gilligan", job="Director")
        credit("episode", cls.episode, "Vince Gilligan", job="Writer")
        credit("episode", cls.episode, "Guest Star", role=Credit.Role.GUEST)

    def test_a_series_names_its_creators_as_its_directors(self):
        obj = tv_ap_object(self.show, "show")

        self.assertEqual(obj["director"], ["Vince Gilligan"])
        self.assertEqual(obj["actor"], ["Bryan Cranston"])

    def test_a_series_with_no_creator_names_its_directors_most_episodes_first(self):
        Credit.objects.filter(show=self.show, role=Credit.Role.CREATOR).delete()

        obj = tv_ap_object(self.show, "show")

        self.assertEqual(obj["director"], ["Michelle MacLaren", "Adam Bernstein"])

    def test_a_season_names_its_directors_and_cast(self):
        obj = tv_ap_object(self.season, "season")

        self.assertEqual(obj["director"], ["Adam Bernstein", "Bronwen Hughes"])
        self.assertEqual(obj["actor"], ["Bryan Cranston"])

    def test_an_episode_carries_no_people(self):
        obj = tv_ap_object(self.episode, "episode")

        for field in ("director", "playwright", "actor"):
            self.assertNotIn(field, obj)
