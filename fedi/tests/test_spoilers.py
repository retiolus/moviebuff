"""What a card says about an episode is folded for a reader who has not reached it."""

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.template.loader import render_to_string
from django.test import TestCase, override_settings
from django.utils import timezone, translation

from fedi.cards import build_card, local_author
from fedi.spoilers import guard
from tv.models import TvEpisode, TvSeason, TvShow
from tv.services import quick_watch, set_watchlist


def episode_note(episode_number, *, review="The twist at the end!", spans=None):
    """Return the Note a peer publishes for an episode of Severance."""
    mark = {"type": "episode", "tmdb_id": 95396, "season_number": 1}
    level_tag = "TVEpisode"
    if spans is None:
        mark["episode_number"] = episode_number
    else:
        mark = {**mark, "type": "season", "watched": spans}
        level_tag = "TVSeason"
    return {
        "id": "https://peer.example/notes/1",
        "type": "Note",
        "content": "Watched an episode of Severance.",
        "tv": mark,
        "tag": [{"type": level_tag, "href": "https://peer.example/tv/1", "name": "Severance"}],
        "watchState": "complete",
        "review": review,
    }


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class SpoilerGuardTests(TestCase):
    def setUp(self):
        self.reader = get_user_model().objects.create_user("alice", password="pwd")
        self.show = TvShow.objects.create(
            tmdb_id=95396, title="Severance", first_air_date="2022-02-18"
        )
        self.season = TvSeason.objects.create(show=self.show, season_number=1, episode_count=9)
        aired = timezone.localdate() - timedelta(days=30)
        for n in range(1, 10):
            TvEpisode.objects.create(
                season=self.season, episode_number=n, name=f"Chapter {n}", air_date=aired
            )

    def reach(self, number):
        quick_watch(self.reader, self.season.episodes.get(episode_number=number))

    def card(self, obj, **kwargs):
        card = build_card(obj, **kwargs)
        guard([card], self.reader)
        return card

    def drawn(self, card):
        with translation.override("en"):
            return render_to_string(
                "moviebuff/partials/activity_card.html", {"card": card, "quiet": True}
            )

    def test_an_episode_past_the_reader_is_folded_with_where_they_are(self):
        self.reach(1)

        card = self.card(episode_note(3))

        self.assertEqual(card["spoiler"], {"at": "S01E01"})
        drawn = self.drawn(card)
        self.assertIn('<details class="activity-spoiler">', drawn)
        self.assertIn("you are at S01E01", drawn)

    def test_the_name_of_an_episode_past_the_reader_is_left_out(self):
        self.reach(1)

        self.assertNotIn("Chapter 3", self.drawn(self.card(episode_note(3))))

    def test_an_episode_the_reader_has_seen_is_shown(self):
        self.reach(5)

        card = self.card(episode_note(3))

        self.assertEqual(card["spoiler"], {})
        drawn = self.drawn(card)
        self.assertNotIn("activity-spoiler", drawn)
        self.assertIn("Chapter 3", drawn)

    def test_a_series_only_on_the_watchlist_is_folded_from_the_start(self):
        set_watchlist(self.reader, self.show)

        card = self.card(episode_note(1))

        self.assertIn("you have not started this series", self.drawn(card))

    def test_a_series_the_reader_does_not_follow_is_shown(self):
        self.assertEqual(self.card(episode_note(3))["spoiler"], {})

    def test_a_reader_who_turned_the_guard_off_reads_everything(self):
        self.reach(1)
        self.reader.userprofile.hides_spoilers = False
        self.reader.userprofile.save()

        self.assertEqual(self.card(episode_note(3))["spoiler"], {})

    def test_a_reader_is_never_hidden_from_their_own_post(self):
        self.reach(1)

        card = self.card(episode_note(3), author=local_author("alice"))

        self.assertEqual(card["spoiler"], {})

    def test_a_sitting_is_folded_when_it_ran_past_the_reader(self):
        self.reach(3)

        card = self.card(episode_note(None, spans=[{"season_number": 1, "first": 2, "last": 4}]))

        self.assertEqual(card["spoiler"], {"at": "S01E03"})

    def test_a_grade_alone_has_nothing_to_fold(self):
        self.reach(1)

        drawn = self.drawn(self.card(episode_note(3, review="")))

        self.assertNotIn("<details", drawn)

    def test_the_answers_under_a_folded_post_are_folded_with_it(self):
        self.reach(1)
        card = self.card(episode_note(3))
        card["thread"] = [
            {
                "id": 1,
                "content_html": "The whole ending, told",
                "author": {"name": "bob"},
                "marks": {},
                "level": 1,
                "published": timezone.now(),
            }
        ]

        with translation.override("en"):
            drawn = render_to_string(
                "moviebuff/partials/activity_replies.html", {"card": card, "full": False}
            )

        self.assertIn('<details class="activity-spoiler">', drawn)


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class ContentWarningTests(TestCase):
    """A peer's content warning folds their words here as it does at home."""

    def note(self, **extra):
        return {
            "id": "https://mastodon.example/notes/1",
            "type": "Note",
            "content": "<p>Bruce Willis was dead all along</p>",
            **extra,
        }

    def drawn(self, obj):
        with translation.override("en"):
            return render_to_string(
                "moviebuff/partials/activity_card.html", {"card": build_card(obj), "quiet": True}
            )

    def test_the_words_under_a_warning_are_folded_behind_it(self):
        drawn = self.drawn(self.note(summary="The Sixth Sense, ending", sensitive=True))

        self.assertIn('<details class="activity-spoiler">', drawn)
        self.assertIn("The Sixth Sense, ending", drawn)

    def test_a_note_without_a_warning_is_drawn_open(self):
        self.assertNotIn("<details", self.drawn(self.note()))

    def test_a_warning_is_read_as_plain_text(self):
        card = build_card(self.note(summary="<b>ending</b> &amp; <script>x()</script>more"))

        self.assertEqual(card["warning"], "ending & x()more")

    def test_a_warning_that_is_not_text_is_none(self):
        self.assertEqual(build_card(self.note(summary=["x"]))["warning"], "")

    def test_an_answer_under_a_warning_is_folded(self):
        reply = {
            "id": 1,
            "content_html": "<p>He was dead</p>",
            "warning": "ending",
            "author": {"name": "bob"},
            "marks": {},
            "level": 1,
            "published": timezone.now(),
        }

        with translation.override("en"):
            drawn = render_to_string(
                "moviebuff/partials/activity_reply.html", {"reply": reply, "reply_to": "/x"}
            )

        self.assertIn('<details class="activity-spoiler">', drawn)
        self.assertIn("ending", drawn)
