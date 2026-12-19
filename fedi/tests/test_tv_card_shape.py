"""What a TV card names, what it says about it, and where each part leads."""

from django.template.loader import render_to_string
from django.test import TestCase, override_settings
from django.utils import timezone, translation

from fedi.cards import NOTE, build_card, note_action
from fedi.services.movies import WATCHED, WATCHING
from fedi.services.tv import WIRE_STATE_DISPLAY
from tv.models import TvEpisode, TvSeason, TvShow

SHOW_TMDB = 1433


def episode_note(*, stands="", season=14, episode=18, state="complete"):
    """The Note a peer publishes for one episode ticked off on its own."""
    entry = {
        "type": "episode",
        "tmdb_id": SHOW_TMDB,
        "season_number": season,
        "episode_number": episode,
    }
    if stands:
        entry["stands"] = stands
    return {
        "id": "https://peer.example/notes/1",
        "type": "Note",
        "content": "Watched an episode.",
        "watchState": state,
        "tv": entry,
        "tag": [
            {
                "type": "TVEpisode",
                "href": "https://peer.example/tv/1",
                "name": "American Dad!",
            }
        ],
    }


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class EpisodeCardTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.show = TvShow.objects.create(
            tmdb_id=SHOW_TMDB, title="American Dad!", first_air_date="2005-02-06"
        )
        cls.season = TvSeason.objects.create(show=cls.show, season_number=14, episode_count=22)

    def episode(self, name="The Long Bomb", number=18):
        return TvEpisode.objects.create(
            season=self.season, episode_number=number, name=name, tmdb_episode_id=900 + number
        )

    def said(self, obj):
        with translation.override("en"):
            return render_to_string(
                "moviebuff/partials/activity_verb.html", {"card": build_card(obj)}
            )

    def test_the_sentence_names_the_episode(self):
        self.episode()
        said = self.said(episode_note())
        self.assertIn("watched S14E18", said)
        self.assertNotIn("watched an episode", said)

    def test_a_note_that_names_no_episode_speaks_as_it_always_did(self):
        obj = episode_note()
        obj["tv"].pop("episode_number")
        self.assertIn("watched an episode", self.said(obj))

    def test_the_badge_follows_the_season_the_card_names(self):
        # The title on the card is the series; a green "Watched" beside it would
        # say the series was finished.
        self.episode()
        card = build_card(episode_note(stands="progress"))
        self.assertEqual(card["state"], "watching")

    def test_without_it_the_badge_is_the_episode_s_own_standing(self):
        self.episode()
        self.assertEqual(build_card(episode_note())["state"], "watched")

    def test_a_standing_this_server_does_not_know_is_ignored(self):
        self.episode()
        card = build_card(episode_note(stands="halfway"))
        self.assertEqual(card["state"], "watched")

    def test_the_badge_and_the_shelf_read_one_note_the_same_way(self):
        self.episode()
        for stands, shelf in (("progress", WATCHING), ("complete", WATCHED), ("dropped", NOTE)):
            with self.subTest(stands=stands):
                obj = episode_note(stands=stands)
                self.assertEqual(build_card(obj)["state"], WIRE_STATE_DISPLAY[stands])
                self.assertEqual(note_action(obj), shelf)

    def test_a_name_that_only_repeats_the_number_is_dropped(self):
        self.episode(name="Episode 18")
        self.assertEqual(build_card(episode_note())["details"]["episode_name"], "")

    def test_a_real_title_is_kept(self):
        self.episode(name="The Long Bomb")
        card = build_card(episode_note())
        self.assertEqual(card["details"]["episode_name"], "The Long Bomb")
        self.assertEqual(card["details"]["episode_code"], "S14E18")

    def test_a_title_that_merely_contains_the_number_is_kept(self):
        self.episode(name="18 Miles Out")
        self.assertEqual(build_card(episode_note())["details"]["episode_name"], "18 Miles Out")

    def test_the_name_opens_the_series_and_the_chip_the_episode(self):
        episode = self.episode()
        card = build_card(episode_note())
        self.assertEqual(card["show_href"], self.show.get_absolute_url())
        self.assertEqual(card["href"], episode.get_absolute_url())

    def test_a_season_card_leads_to_the_season(self):
        obj = episode_note()
        obj["tv"] = {"type": "season", "tmdb_id": SHOW_TMDB, "season_number": 14}
        obj["tag"][0]["type"] = "TVSeason"
        card = build_card(obj)
        self.assertEqual(card["show_href"], self.show.get_absolute_url())
        self.assertEqual(card["href"], self.season.get_absolute_url())

    def finished(
        self,
        level,
        *,
        published,
        rating=4.0,
        start="2026-10-03T21:40:00+02:00",
        stands="",
        season=14,
    ):
        """An episode, a season or a series finished on ``start``, posted on ``published``."""
        obj = episode_note(stands=stands)
        if level != "episode":
            obj["tv"] = {"type": level, "tmdb_id": SHOW_TMDB}
        if level == "season":
            obj["tv"]["season_number"] = season
        tags = {"episode": "TVEpisode", "season": "TVSeason", "show": "TVSeries"}
        obj["tag"][0]["type"] = tags[level]
        obj["startTime"] = start
        obj["published"] = published
        if rating is not None:
            obj["rating"] = rating
        return obj

    def test_a_grade_given_after_the_last_episode_says_it_was_rated(self):
        later = "2026-11-12T23:06:00+01:00"
        that_evening = "2026-10-03T22:10:00+02:00"
        for level, rating, published, verb in (
            ("season", 4.0, later, "rated season 14"),
            ("show", 4.0, later, "rated a series"),
            ("season", 4.0, that_evening, "finished a season"),
            ("show", 4.0, that_evening, "finished a series"),
            ("season", None, later, "finished a season"),
        ):
            with self.subTest(level=level, rating=rating, published=published):
                said = self.said(self.finished(level, published=published, rating=rating))
                self.assertIn(verb, said)
        # An episode logged long after it was watched is no rating: only its note says one.
        for stands in ("", "progress"):
            with self.subTest(level="episode", stands=stands):
                said = self.said(self.finished("episode", published=later, stands=stands))
                self.assertIn("watched S14E18", said)

    def test_a_rating_or_a_review_says_so_rather_than_finished(self):
        # Graded and reviewed minutes after the evening that finished it: the note says so, not
        # the clock.
        that_evening = "2026-10-03T22:10:00+02:00"
        for level, post, verb, badge in (
            ("season", "rating", "rated season 14", "state-rating"),
            ("show", "review", "reviewed a series", "state-review"),
            ("season", "review", "reviewed season 14", "state-review"),
            ("episode", "rating", "rated S14E18", "state-rating"),
            ("episode", "review", "reviewed S14E18", "state-review"),
            ("episode", None, "watched S14E18", "state-watched"),
            ("season", None, "finished a season", "state-watched"),
            ("season", "something else", "finished a season", "state-watched"),
        ):
            with self.subTest(level=level, post=post):
                obj = self.finished(level, published=that_evening)
                if post:
                    obj["tv"]["post"] = post
                self.assertIn(verb, self.said(obj))
                self.assertIn(badge, self.badge(obj))
        for post, verb in (("rating", "rated the specials"), ("review", "reviewed the specials")):
            with self.subTest(season=0, post=post):
                obj = self.finished("season", published=that_evening, season=0)
                obj["tv"]["post"] = post
                self.assertIn(verb, self.said(obj))

    def badge(self, obj):
        with translation.override("en"):
            return render_to_string(
                "moviebuff/partials/activity_byline.html",
                {
                    "card": build_card(obj),
                    "author": {"url": "/", "name": "alice", "handle": "@alice"},
                    "visibility": "public",
                    "created": timezone.now(),
                },
            )

    @override_settings(TIME_ZONE="Europe/Paris")
    def test_a_sitting_elsewhere_is_read_on_its_own_clock(self):
        # Finished and graded the same day where the author lives: already tomorrow in Paris for
        # New York, still yesterday for Tokyo.
        for start, published in (
            ("2026-11-12T20:00:00-05:00", "2026-11-13T01:05:00Z"),
            ("2026-11-12T00:00:00+09:00", "2026-11-12T01:00:00Z"),
        ):
            with self.subTest(start=start):
                said = self.said(self.finished("season", start=start, published=published))
                self.assertIn("finished a season", said)

    def test_a_start_time_that_is_not_a_string_draws_a_card_all_the_same(self):
        obj = self.finished("season", published="2026-11-12T23:06:00+01:00")
        obj["startTime"] = 5
        obj["content"] = "Watched a season on 2026-10-03."

        self.assertIn("rated season 14", self.said(obj))

    def test_a_series_this_server_does_not_hold_has_one_address_for_both(self):
        self.show.delete()
        card = build_card(episode_note())
        self.assertEqual(card["show_href"], "")
        self.assertTrue(card["href"])
