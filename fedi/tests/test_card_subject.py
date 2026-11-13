"""What a card says the thing is, beside the title it puts on it."""

from django.test import TestCase, override_settings

from fedi.cards import MOVIE, build_card
from fedi.services.tv import ensure_subject_from_note
from movies.models import Movie
from tv.models import TvEpisode, TvSeason, TvShow


def tv_note(level, **identity):
    """Return the Note a peer publishes for something it watched on a series."""
    return {
        "id": "https://peer.example/notes/1",
        "type": "Note",
        "content": "Watched something.",
        "tv": {"type": level, "tmdb_id": 95396, **identity},
        "tag": [
            {
                "type": {
                    "show": "TVShow",
                    "season": "TVSeason",
                    "episode": "TVEpisode",
                }[level],
                "href": "https://peer.example/tv/1",
                "name": "Severance",
            }
        ],
        "watchState": "complete",
    }


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class MovieSubjectTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.movie = Movie.objects.create(
            tmdb_id=1,
            title="Dune: Part Two",
            overview="Test",
            release_date="2024-03-01",
            runtime="166",
            genres=["Science Fiction", "Adventure"],
            tmdb_poster_path="https://img.example/dune.jpg",
        )

    def test_a_film_is_named_and_dated_apart(self):
        # The card draws the two differently, so it is handed the two.
        card = build_card({"id": "https://remote/note/1"}, movie=self.movie)
        self.assertEqual(card["kind"], MOVIE)
        self.assertEqual(card["title"], "Dune: Part Two")
        self.assertEqual(card["year"], 2024)
        self.assertEqual(card["headline"], "Dune: Part Two (2024)")

    def test_a_film_states_how_long_it_runs_and_what_it_is(self):
        card = build_card({"id": "https://remote/note/1"}, movie=self.movie)
        self.assertEqual(card["details"]["runtime"], 166)
        # One genre and not the list: a card states, it does not catalogue.
        self.assertEqual(card["details"]["genre"], "Science Fiction")

    def test_a_film_nobody_has_enriched_states_nothing_it_does_not_know(self):
        bare = Movie.objects.create(tmdb_id=2, title="Untitled", overview="")
        card = build_card({"id": "https://remote/note/2"}, movie=bare)
        self.assertIsNone(card["year"])
        self.assertIsNone(card["details"]["runtime"])
        self.assertEqual(card["details"]["genre"], "")

    def test_a_film_we_do_not_hold_keeps_the_name_its_server_wrote(self):
        # Splitting a year back out of it would be guessing at their punctuation.
        obj = {
            "id": "https://remote/note/3",
            "content": "Watched it",
            "tag": [
                {
                    "type": "Movie",
                    "name": "Ponyo (2008)",
                    "href": "https://remote/movies/details/3/",
                }
            ],
        }
        card = build_card(obj)
        self.assertEqual(card["kind"], MOVIE)
        self.assertEqual(card["title"], "Ponyo (2008)")
        self.assertIsNone(card["year"])

    def test_a_note_from_a_server_that_knows_no_films_is_about_no_kind_of_thing(self):
        card = build_card({"id": "https://remote/note/4", "content": "hello"})
        self.assertEqual(card["kind"], "")


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class TvSubjectTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.show = TvShow.objects.create(
            tmdb_id=95396,
            title="Severance",
            first_air_date="2022-02-18",
            genres=["Drama", "Mystery"],
        )
        cls.season = TvSeason.objects.create(show=cls.show, season_number=2, episode_count=10)
        cls.episode = TvEpisode.objects.create(season=cls.season, episode_number=7, name="Legacy")

    def test_a_series_is_what_the_card_names_at_every_level(self):
        # A season of Severance is Severance; which season it was is stated
        # beside the title rather than folded into it.
        for level in ("show", "season", "episode"):
            with self.subTest(level=level):
                card = build_card(tv_note(level, season_number=2, episode_number=7))
                self.assertEqual(card["kind"], level)
                self.assertEqual(card["title"], "Severance")
                self.assertEqual(card["year"], 2022)

    def test_an_episode_states_where_in_the_series_it_sits(self):
        card = build_card(tv_note("episode", season_number=2, episode_number=7))
        self.assertEqual(card["details"]["season_number"], 2)
        self.assertEqual(card["details"]["episode_number"], 7)
        self.assertEqual(card["details"]["episode_name"], "Legacy")

    def test_a_season_states_how_much_of_it_there_is(self):
        card = build_card(tv_note("season", season_number=2))
        self.assertEqual(card["details"]["season_number"], 2)
        self.assertEqual(card["details"]["episode_count"], 10)

    def test_a_season_nobody_has_counted_states_no_length(self):
        # Zero is what the row holds until TMDB has said, not a season of none.
        self.season.episode_count = 0
        self.season.save()
        card = build_card(tv_note("season", season_number=2))
        self.assertIsNone(card["details"]["episode_count"])

    def test_a_series_states_what_it_is_about(self):
        card = build_card(tv_note("show"))
        self.assertEqual(card["details"]["genre"], "Drama")

    def test_a_series_we_do_not_hold_is_still_drawn_as_what_it_is(self):
        # The note names the level and the numbers under it, which is enough to
        # say "episode" rather than leaving the card with an untyped title.
        self.show.delete()
        card = build_card(tv_note("episode", season_number=2, episode_number=7))
        self.assertEqual(card["kind"], "episode")
        self.assertEqual(card["title"], "Severance")
        self.assertEqual(card["details"]["season_number"], 2)
        self.assertEqual(card["details"]["episode_number"], 7)

    def test_an_episode_this_server_cannot_place_is_not_taken_for_its_season(self):
        # Its note is tagged with the season, for a catalogue to file it there.
        obj = tv_note("episode", season_number=2, episode_number=11)
        obj["tag"][0].update(
            type="TVSeason", href=f"https://example.com{self.season.get_absolute_url()}"
        )

        self.assertIsNone(ensure_subject_from_note(obj))
