"""What accounts elsewhere gave a series has to count somewhere.

A film's page has always shown two figures — what members gave it, and what
accounts on other servers did — and a series' page showed only the first. The
peers' entries were stored, listed under "from other servers", and averaged
nowhere: a grade from a peer counted for nothing the moment it was about a show.
"""

from datetime import UTC, datetime

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from fedi.models import FediRemoteActor
from tv.models import FediRemoteTvReview, TvEpisode, TvSeason, TvShow, TvWatch
from tv.selectors import remote_rating


def moment(day: int) -> datetime:
    return datetime(2026, 8, day, 12, 0, tzinfo=UTC)


class RemoteRatingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.show = TvShow.objects.create(tmdb_id=95396, title="Severance")
        cls.season = TvSeason.objects.create(show=cls.show, season_number=1)
        cls.episode = TvEpisode.objects.create(season=cls.season, episode_number=1)
        cls.bob = FediRemoteActor.objects.create(
            id="https://catalogue.example/users/bob", username="bob", host="catalogue.example"
        )
        cls.ana = FediRemoteActor.objects.create(
            id="https://peer.example/users/ana", username="ana", host="peer.example"
        )

    def grade(self, actor, subject_field, subject, rating, *, day=18, ap_id=None):
        return FediRemoteTvReview.objects.create(
            audience="public",
            ap_id=ap_id or f"https://{actor.host}/notes/{FediRemoteTvReview.objects.count() + 1}",
            remote_actor=actor,
            rating=rating,
            published=moment(day),
            watch_state="complete",
            **{subject_field: subject},
        )

    def test_a_peers_grade_counts(self):
        self.grade(self.bob, "show", self.show, 4.0)

        self.assertEqual(remote_rating(self.show), (4.0, 1))

    def test_two_accounts_are_averaged(self):
        self.grade(self.bob, "show", self.show, 4.0)
        self.grade(self.ana, "show", self.show, 3.0)

        self.assertEqual(remote_rating(self.show), (3.5, 2))

    def test_an_account_that_graded_it_twice_counts_once(self):
        self.grade(self.bob, "show", self.show, 2.0, day=17)
        self.grade(self.bob, "show", self.show, 5.0, day=19)

        self.assertEqual(remote_rating(self.show), (5.0, 1))

    def test_a_grade_saying_when_beats_one_that_says_nothing(self):
        # A NULL wins a plain descending order, which would have an undated grade
        # stand for an account's latest word on a show.
        old = self.grade(self.bob, "show", self.show, 1.0)
        old.published = None
        old.save(update_fields=["published"])
        self.grade(self.bob, "show", self.show, 4.0, day=15)

        self.assertEqual(remote_rating(self.show), (4.0, 1))

    def test_a_grade_given_a_season_folds_into_the_show(self):
        # As a member's does: the two lines a page shows are the same
        # measurement of two populations.
        self.grade(self.bob, "season", self.season, 5.0)

        self.assertEqual(remote_rating(self.show), (5.0, 1))
        self.assertEqual(remote_rating(self.season), (5.0, 1))

    def test_an_episode_counts_towards_its_season_and_its_show(self):
        self.grade(self.bob, "episode", self.episode, 3.0)

        self.assertEqual(remote_rating(self.season), (3.0, 1))
        self.assertEqual(remote_rating(self.show), (3.0, 1))

    def test_a_watchlist_entry_with_no_grade_is_not_a_grade(self):
        FediRemoteTvReview.objects.create(
            audience="public",
            ap_id="https://catalogue.example/notes/9",
            remote_actor=self.bob,
            show=self.show,
            watch_state="wishlist",
            published=moment(18),
        )

        self.assertEqual(remote_rating(self.show), (None, 0))

    def test_a_show_nobody_elsewhere_graded_says_so(self):
        self.assertEqual(remote_rating(self.show), (None, 0))


@override_settings(ROOT_URLCONF="moviebuff.urls")
class RemoteRatingOnThePageTests(TestCase):
    """The figure reaches the page, drawn as a film's page draws it."""

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username="alice", password="pwd")
        cls.show = TvShow.objects.create(tmdb_id=95396, title="Severance")
        cls.actor = FediRemoteActor.objects.create(
            id="https://catalogue.example/users/bob", username="bob", host="catalogue.example"
        )
        FediRemoteTvReview.objects.create(
            audience="public",
            ap_id="https://catalogue.example/notes/1",
            remote_actor=cls.actor,
            show=cls.show,
            rating=4.5,
            watch_state="complete",
            published=moment(18),
        )

    def test_the_show_page_says_what_accounts_elsewhere_gave_it(self):
        response = self.client.get(reverse("tv_show", args=[self.show.id]))

        self.assertEqual(response.context["fedi_rating_average"], 4.5)
        self.assertEqual(response.context["fedi_rating_count"], 1)
        self.assertContains(response, "Other servers")

    def test_it_is_kept_apart_from_what_members_gave(self):
        TvWatch.objects.create(user=self.user, show=self.show, rating=1.0, watched_date=moment(18))

        response = self.client.get(reverse("tv_show", args=[self.show.id]))

        self.assertEqual(response.context["rating_shown"], 1.0)
        self.assertEqual(response.context["fedi_rating_average"], 4.5)
