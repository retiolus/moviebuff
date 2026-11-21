"""One episode, one spelling.

The site wrote an episode two ways. A note's sentence and the card drawn from it
said "S01E02"; the trail, the heading, the tab and every line of a history said
"S1E2" — and so did the ``name`` on the tag of the very note whose sentence said
the other. A card and the page it opened named the same episode differently, and
the one place that documented the rule documented the spelling the pages did not
use.
"""

from django.contrib.auth import get_user_model
from django.test import TestCase

from fedi.services.tv import episode_code, tv_subject_label
from tv.models import TvEpisode, TvSeason, TvShow
from tv.selectors import subject_history
from tv.services.viewings import quick_watch
from tv.templatetags.tv_tags import episode_span

CODE = "S01E02"


class OneSpellingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("alice", password="pwd")
        cls.show = TvShow.objects.create(tmdb_id=1, title="The Leftovers")
        cls.season = TvSeason.objects.create(show=cls.show, season_number=1, episode_count=2)
        cls.first = TvEpisode.objects.create(season=cls.season, episode_number=1)
        cls.episode = TvEpisode.objects.create(
            season=cls.season, episode_number=2, name="Penguin One, Us Zero"
        )

    def test_the_page_writes_it_that_way_in_the_trail_the_heading_and_the_tab(self):
        response = self.client.get(self.episode.get_absolute_url())
        # Three times over: the last step of the trail, the tag before the
        # episode's title, and the browser tab.
        self.assertEqual(response.content.decode().count(CODE), 3)
        self.assertNotContains(response, "S1E2")

    def test_a_history_row_writes_it_that_way(self):
        quick_watch(self.user, self.episode)
        rows = subject_history(self.season, self.user)
        self.assertEqual([row["label"] for row in rows if row["kind"] == "session"], [CODE])

    def test_the_name_a_note_carries_writes_it_that_way(self):
        self.assertIn(CODE, tv_subject_label(self.episode, "episode"))

    def test_the_sentence_a_sitting_publishes_writes_it_that_way(self):
        said = episode_span([{"season_number": 1, "first": 2, "last": 2}])
        self.assertEqual(said, CODE)

    def test_every_one_of_them_comes_from_the_same_place(self):
        self.assertEqual(episode_code(1, 2), CODE)
