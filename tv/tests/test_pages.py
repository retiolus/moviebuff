"""The catalogue pages render, and search reaches TMDB without hitting it in a test."""

import datetime
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import User
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from fedi.models import FediFollowing
from fedi.utils_actor import ensure_activitypub_identity
from moviebuff.pagination import REVIEWS_PER_PAGE
from tv.models import TvEpisode, TvProgress, TvSeason, TvShow, TvWatch
from tv.tests.factories import logged_watch


class CataloguePageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.show = TvShow.objects.create(
            tmdb_id=1399, title="Game of Thrones", overview="Nine noble families."
        )
        cls.season = TvSeason.objects.create(show=cls.show, season_number=1, name="Season 1")
        cls.episode = TvEpisode.objects.create(
            season=cls.season, episode_number=1, name="Winter Is Coming", tmdb_episode_id=63056
        )

    def test_the_old_landing_forwards_off_the_retired_tv_section(self):
        # There is no TV landing any more; /tv/ forwards to the member's own page.
        self.assertEqual(self.client.get(reverse("tv_home")).status_code, 302)

    def test_the_show_page_lists_its_seasons(self):
        response = self.client.get(self.show.get_absolute_url())
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Game of Thrones")
        self.assertContains(response, "Season 1")

    @override_settings(
        ACTIVITYPUB_DOMAIN="https://moviebuff.social",
        ALLOWED_HOSTS=["testserver", "mirror.test"],
    )
    def test_share_metadata_names_the_show_and_uses_its_poster(self):
        self.show.tmdb_poster_path = "/poster.jpg"
        self.show.save(update_fields=["tmdb_poster_path"])
        with patch("tv.views.ensure_show", return_value=self.show):
            response = self.client.get(self.show.get_absolute_url(), HTTP_HOST="mirror.test")
        body = response.content.decode()

        self.assertContains(
            response,
            f'<link rel="canonical" href="https://moviebuff.social{self.show.get_absolute_url()}">',
        )
        self.assertContains(
            response,
            f'<meta property="og:url" content="https://moviebuff.social{self.show.get_absolute_url()}">',
        )
        self.assertContains(response, '<meta property="og:title" content="Game of Thrones">')
        self.assertContains(response, '<meta property="og:type" content="video.tv_show">')
        self.assertContains(
            response,
            '<meta property="og:image" content="https://image.tmdb.org/t/p/w500/poster.jpg">',
        )
        head = body.split("</head>", 1)[0]
        self.assertNotIn("og:description", head)
        self.assertNotIn('name="description"', head)

    def test_share_metadata_omits_a_missing_poster(self):
        with patch("tv.views.ensure_show", return_value=self.show):
            response = self.client.get(self.show.get_absolute_url())

        self.assertNotContains(response, 'property="og:image"')

    def test_the_season_page_lists_its_episodes(self):
        response = self.client.get(self.season.get_absolute_url())
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Winter Is Coming")

    def test_the_episode_page_renders(self):
        response = self.client.get(self.episode.get_absolute_url())
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Winter Is Coming")


class SubjectReviewTests(TestCase):
    """Who wrote what about a subject, and what the reader may do with their own.

    It used to be two lists: "Your viewings" above the reviews, holding the
    reader's own review filed as a viewing, repeating the day and the grade the
    card beside it already gave.
    """

    @classmethod
    def setUpTestData(cls):
        cls.show = TvShow.objects.create(tmdb_id=1399, title="Game of Thrones")
        cls.season = TvSeason.objects.create(show=cls.show, season_number=1)
        cls.episode = TvEpisode.objects.create(
            season=cls.season, episode_number=1, name="Winter Is Coming"
        )
        cls.user = User.objects.create_user("viewer", password="pass-for-tests")
        cls.other = User.objects.create_user("stranger", password="pass-for-tests")

    def watch(self, user, subject_field, subject, **kwargs):
        return logged_watch(
            user=user, watched_date=timezone.now(), **{subject_field: subject}, **kwargs
        )

    def test_the_readers_own_review_leads_the_reviews(self):
        self.watch(self.other, "show", self.show, review="Theirs.")
        self.watch(self.user, "show", self.show, review="Mine.")
        self.client.force_login(self.user)
        body = self.client.get(self.show.get_absolute_url()).content.decode()
        self.assertNotIn("tv-diary-title", body)
        reviews = body[body.index("tv-reviews-title") :]
        self.assertLess(reviews.index("Mine."), reviews.index("Theirs."))

    def test_a_viewing_the_reader_wrote_nothing_about_is_not_a_review(self):
        self.watch(self.user, "episode", self.episode, rating=4.0)
        self.client.force_login(self.user)
        response = self.client.get(self.episode.get_absolute_url())
        self.assertContains(response, "No one has reviewed this episode yet.")

    def test_the_readers_own_review_carries_what_can_be_done_with_it(self):
        mine = self.watch(self.user, "season", self.season, review="Mine.")
        self.client.force_login(self.user)
        response = self.client.get(self.season.get_absolute_url())
        self.assertContains(response, reverse("tv_edit_watch", args=[mine.id]))
        self.assertContains(response, reverse("tv_delete_watch", args=[mine.id]))

    def test_nobody_elses_review_offers_the_controls_for_it(self):
        theirs = self.watch(self.other, "season", self.season, review="Theirs.")
        self.client.force_login(self.user)
        response = self.client.get(self.season.get_absolute_url())
        self.assertContains(response, "Theirs.")
        self.assertNotContains(response, reverse("tv_edit_watch", args=[theirs.id]))
        self.assertNotContains(response, reverse("tv_delete_watch", args=[theirs.id]))

    def test_a_review_carries_the_band_a_post_carries(self):
        # A review is a post, and the row draws what a card draws under one: a
        # like, an answer, a boost, and the day it was watched as the way in.
        mine = self.watch(self.user, "show", self.show, review="Mine.")
        mine.refresh_from_db()
        self.assertTrue(mine.ap_object_id)
        self.client.force_login(self.user)
        response = self.client.get(self.show.get_absolute_url())
        self.assertContains(response, 'class="activity-action activity-like')
        self.assertContains(response, 'class="activity-action activity-boost')
        self.assertContains(response, "0 replies")
        self.assertContains(response, f'href="{mine.ap_object_id}"')

    def test_a_visitor_reads_the_reviews_and_is_offered_nothing_to_do_with_them(self):
        theirs = self.watch(self.other, "show", self.show, review="Theirs.")
        response = self.client.get(self.show.get_absolute_url())
        self.assertContains(response, "Theirs.")
        self.assertNotContains(response, reverse("tv_delete_watch", args=[theirs.id]))


class LegacySearchTests(SimpleTestCase):
    """Finding a show is the one catalogue search now; the show-only address forwards there."""

    def test_the_show_only_address_forwards_to_the_unified_search(self):
        response = self.client.get(reverse("tv_search"), {"q": "thrones"})
        self.assertRedirects(
            response,
            f"{reverse('search')}?q=thrones",
            fetch_redirect_response=False,
        )


class TmdbRedirectTests(TestCase):
    def setUp(self):
        # Only a member's request may reach out (moviebuff.throttle.may_reach_out).
        self.client.force_login(get_user_model().objects.create_user(username="signed_in_reader"))

    @patch("tv.services.catalogue.TMDbConnector")
    def test_a_tmdb_id_ingests_the_show_and_lands_on_its_page(self, connector_cls):
        connector_cls.return_value.get_tv_details.return_value = {
            "id": 555,
            "name": "New Show",
            "seasons": [],
            "external_ids": {},
        }
        response = self.client.get(reverse("tv_tmdb_redirect", args=[555]))
        show = TvShow.objects.get(tmdb_id=555)
        self.assertRedirects(response, show.get_absolute_url())


class TheBlockOfAccountsYouFollowTests(TestCase):
    """What a series' three pages say about the people the reader follows."""

    @classmethod
    def setUpTestData(cls):
        cls.show = TvShow.objects.create(tmdb_id=95396, title="Severance")
        cls.season = TvSeason.objects.create(show=cls.show, season_number=2, episode_count=10)
        cls.episodes = [
            TvEpisode.objects.create(season=cls.season, episode_number=n) for n in (1, 5)
        ]

    def setUp(self):
        self.reader = self._member("alice")
        self.client.force_login(self.reader)

    def _member(self, username):
        user = get_user_model().objects.create_user(username, password="pwd")
        ensure_activitypub_identity(user, expose=True)
        return user

    def _followed(self, username):
        user = self._member(username)
        FediFollowing.objects.create(
            actor=self.reader.fediactor,
            remote_actor_id=user.fediactor.actor_id,
            state=FediFollowing.ACCEPTED,
        )
        return user

    def _block(self, subject):
        body = self.client.get(subject.get_absolute_url()).content.decode()
        return body.split('id="circle-title"')[1] if 'id="circle-title"' in body else ""

    def test_the_show_page_says_how_far_they_have_got(self):
        bob = self._followed("bob")
        for episode in self.episodes:
            TvWatch.objects.create(user=bob, episode=episode, watched_date=timezone.now())

        block = self._block(self.show)

        self.assertIn("bob", block)
        self.assertIn("S02E05", block)

    def test_the_show_page_says_who_gave_up_on_it(self):
        bob = self._followed("bob")
        TvProgress.objects.create(user=bob, show=self.show, state=TvProgress.DROPPED)

        self.assertIn("state-dropped", self._block(self.show))

    def test_the_season_page_answers_for_that_season(self):
        bob = self._followed("bob")
        TvWatch.objects.create(user=bob, season=self.season, watched_date=timezone.now())

        self.assertIn("bob", self._block(self.season))

    def test_the_episode_page_answers_for_that_episode(self):
        bob = self._followed("bob")
        TvWatch.objects.create(user=bob, episode=self.episodes[0], watched_date=timezone.now())

        self.assertIn("bob", self._block(self.episodes[0]))
        self.assertEqual(self._block(self.episodes[1]), "")

    def test_a_visitor_who_is_not_signed_in_gets_no_block(self):
        bob = self._followed("bob")
        TvWatch.objects.create(user=bob, episode=self.episodes[0], watched_date=timezone.now())
        self.client.logout()

        self.assertEqual(self._block(self.show), "")

    def test_a_followed_members_review_leads_the_others(self):
        stranger = self._member("stranger")
        TvWatch.objects.create(
            user=stranger, show=self.show, watched_date=timezone.now(), review="By a stranger."
        )
        bob = self._followed("bob")
        TvWatch.objects.create(
            user=bob, show=self.show, watched_date=timezone.now(), review="By somebody I follow."
        )

        body = self.client.get(self.show.get_absolute_url()).content.decode()

        self.assertLess(body.index("By somebody I follow."), body.index("By a stranger."))


class ReviewsArriveAScreenfulAtATimeTests(TestCase):
    """A series' pages held every review ever written about it."""

    @classmethod
    def setUpTestData(cls):
        cls.show = TvShow.objects.create(tmdb_id=1396, title="Breaking Bad")
        cls.rest = reverse("tv_reviews", args=["show", cls.show.id])
        for n in range(REVIEWS_PER_PAGE + 4):
            user = get_user_model().objects.create_user(f"member{n}", password="pwd")
            TvWatch.objects.create(
                user=user,
                show=cls.show,
                watched_date=timezone.now() - datetime.timedelta(days=n),
                review=f"Review number {n}.",
            )

    def test_the_show_page_shows_one_screenful_and_the_way_to_the_rest(self):
        body = self.client.get(self.show.get_absolute_url()).content.decode()

        self.assertEqual(body.count("Review number "), REVIEWS_PER_PAGE)
        self.assertIn(f"{self.rest}?page=2", body)

    def test_the_rest_is_a_page_somebody_without_script_can_open(self):
        response = self.client.get(self.rest, {"page": 2})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "<html")
        self.assertContains(response, "Reviews of Breaking Bad")
        self.assertContains(response, "Review number 11.")
