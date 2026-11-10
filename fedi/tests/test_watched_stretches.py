"""Which episodes an evening covered — the same statement on every surface.

A shelf state says a season is under way, and says exactly that of the first
evening spent on it and of the fifth. Three sittings on one season used to reach
a reader as three cards word for word the same. The stretches of episodes are
what tells them apart: the note states them in its own sentence for a server
that renders nothing else, and carries them as a field beside it so a card is
drawn from the same numbers rather than from the prose.
"""

from django.template.loader import render_to_string
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import translation

from fedi.cards import build_card
from fedi.services.tv import (
    MAX_EPISODE_SPANS,
    episode_labels,
    episode_spans,
    episodes_in,
    watched_spans_of,
)
from tv.models import TvSeason, TvShow


def tv_note(watched=None, *, state="progress", level="season", season_number=1):
    """Return the Note a peer publishes for an evening spent on a season."""
    entry = {"type": level, "tmdb_id": 95396, "season_number": season_number}
    if watched is not None:
        entry["watched"] = watched
    return {
        "id": "https://peer.example/notes/1",
        "type": "Note",
        "content": "Watched episodes 1 and 2 of Severance.",
        "tv": entry,
        "tag": [
            {
                "type": "TVSeason" if level == "season" else "TVShow",
                "href": "https://peer.example/tv/1",
                "name": "Severance",
            }
        ],
        "watchState": state,
    }


class EpisodeSpanTests(SimpleTestCase):
    def test_numbers_that_follow_each_other_are_one_stretch(self):
        self.assertEqual(
            episode_spans([(1, 1), (1, 2), (1, 3)]),
            [{"season_number": 1, "first": 1, "last": 3}],
        )

    def test_a_gap_starts_a_new_stretch(self):
        self.assertEqual(
            episode_spans([(1, 1), (1, 2), (1, 5), (1, 6)]),
            [
                {"season_number": 1, "first": 1, "last": 2},
                {"season_number": 1, "first": 5, "last": 6},
            ],
        )

    def test_a_season_boundary_breaks_a_stretch(self):
        # Season two's first episode follows season one's last in time and in
        # nothing else, so the two never join.
        self.assertEqual(
            episode_spans([(1, 10), (2, 1)]),
            [
                {"season_number": 1, "first": 10, "last": 10},
                {"season_number": 2, "first": 1, "last": 1},
            ],
        )

    def test_the_order_they_were_ticked_in_does_not_matter(self):
        self.assertEqual(
            episode_spans([(1, 3), (1, 1), (1, 2), (1, 3)]),
            [{"season_number": 1, "first": 1, "last": 3}],
        )

    def test_an_evening_too_long_to_be_one_says_nothing(self):
        # Cut short rather than truncated: half a run stated as the whole of one
        # is worse than a card with no stretches on it.
        every_other = [(1, number) for number in range(1, 2 * MAX_EPISODE_SPANS + 4, 2)]
        self.assertEqual(episode_spans(every_other), [])

    def test_how_many_episodes_a_run_of_stretches_covers(self):
        self.assertEqual(episodes_in(episode_spans([(1, 1), (1, 2), (1, 5)])), 3)


class EpisodeLabelTests(SimpleTestCase):
    def test_a_stretch_of_two_is_a_stretch_like_any_other(self):
        # One rule and not two: the numbers already say how many there are.
        self.assertEqual(
            episode_labels(episode_spans([(1, 10), (1, 11)])),
            [{"first": "S01E10", "last": "E11", "shape": "run"}],
        )
        self.assertEqual(
            episode_labels(episode_spans([(1, 10), (1, 11), (1, 12)])),
            [{"first": "S01E10", "last": "E12", "shape": "run"}],
        )

    def test_one_episode_is_itself(self):
        self.assertEqual(
            episode_labels(episode_spans([(1, 4)])),
            [{"first": "S01E04", "last": "E04", "shape": "one"}],
        )

    def test_every_stretch_carries_its_season(self):
        # Bare numbers leave the reader asking which season, and the byline that
        # carries them names the series and nothing else.
        self.assertEqual(
            episode_labels(episode_spans([(1, 19), (1, 20), (2, 1)])),
            [
                {"first": "S01E19", "last": "E20", "shape": "run"},
                {"first": "S02E01", "last": "E01", "shape": "one"},
            ],
        )


class ReadingAPeersStretchesTests(SimpleTestCase):
    """Remote data, read as remote data."""

    def spans(self, watched):
        return watched_spans_of({"tv": {"type": "season", "watched": watched}})

    def test_a_note_that_says_nothing_of_episodes_yields_nothing(self):
        self.assertEqual(watched_spans_of({}), [])
        self.assertEqual(watched_spans_of({"tv": "season one"}), [])
        self.assertEqual(watched_spans_of({"tv": {"type": "season"}}), [])

    def test_stretches_are_read_back_as_they_were_written(self):
        said = [{"season_number": 1, "first": 1, "last": 2}]
        self.assertEqual(self.spans(said), said)

    def test_numbers_written_as_words_are_read_where_they_can_be(self):
        self.assertEqual(
            self.spans([{"season_number": "1", "first": "5", "last": "9"}]),
            [{"season_number": 1, "first": 5, "last": 9}],
        )

    def test_a_stretch_that_makes_no_sense_is_dropped_and_the_rest_kept(self):
        self.assertEqual(
            self.spans(
                [
                    "not a stretch",
                    {"season_number": 1, "first": 9, "last": 5},
                    {"season_number": 1, "first": 0, "last": 2},
                    {"season_number": 1, "first": None, "last": 2},
                    {"season_number": 1, "first": 3, "last": 4},
                ]
            ),
            [{"season_number": 1, "first": 3, "last": 4}],
        )

    def test_a_list_long_enough_to_be_a_point_is_dropped_whole(self):
        said = [
            {"season_number": 1, "first": n, "last": n} for n in range(1, MAX_EPISODE_SPANS + 2)
        ]
        self.assertEqual(self.spans(said), [])
        self.assertEqual(watched_spans_of({"tv": {"watched": "1-19"}}), [])


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class CardTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.show = TvShow.objects.create(
            tmdb_id=95396, title="Severance", first_air_date="2022-02-18"
        )
        cls.season = TvSeason.objects.create(show=cls.show, season_number=1, episode_count=10)

    def test_a_card_states_what_the_evening_covered(self):
        card = build_card(tv_note([{"season_number": 1, "first": 1, "last": 2}]))
        self.assertEqual(
            card["details"]["episode_spans"], [{"season_number": 1, "first": 1, "last": 2}]
        )
        self.assertEqual(card["details"]["episodes_watched"], 2)

    def test_an_evening_in_too_many_pieces_keeps_its_count_and_drops_the_rest(self):
        card = build_card(
            tv_note([{"season_number": 1, "first": n, "last": n} for n in (1, 3, 5, 7)])
        )
        self.assertEqual(card["details"]["episode_spans"], [])
        self.assertEqual(card["details"]["episodes_watched"], 4)

    def test_an_entry_that_covers_no_evening_says_nothing_of_episodes(self):
        card = build_card(tv_note())
        self.assertEqual(card["details"]["episode_spans"], [])
        self.assertIsNone(card["details"]["episodes_watched"])


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class SentenceTests(TestCase):
    """The card's own sentence, which is the note's sentence in another language."""

    @classmethod
    def setUpTestData(cls):
        cls.show = TvShow.objects.create(
            tmdb_id=95396, title="Severance", first_air_date="2022-02-18"
        )
        cls.season = TvSeason.objects.create(show=cls.show, season_number=1, episode_count=10)

    def said(self, obj):
        with translation.override("en"):
            return render_to_string(
                "moviebuff/partials/activity_verb.html", {"card": build_card(obj)}
            )

    def test_the_card_says_which_episodes(self):
        said = self.said(
            tv_note(
                [
                    {"season_number": 1, "first": 1, "last": 2},
                    {"season_number": 1, "first": 5, "last": 9},
                ]
            )
        )
        self.assertIn("watched S01E01–E02, S01E05–E09", said)

    def test_an_evening_in_too_many_pieces_is_said_as_a_number(self):
        said = self.said(
            tv_note([{"season_number": 1, "first": n, "last": n} for n in (1, 3, 5, 7)])
        )
        self.assertIn("watched 4 episodes", said)

    def test_an_entry_that_covers_no_evening_speaks_as_it_always_did(self):
        # A standing changed by hand, and every note published before the field
        # existed.
        self.assertIn("is watching a season", self.said(tv_note()))
