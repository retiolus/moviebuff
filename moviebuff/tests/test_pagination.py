"""A long list is read by scrolling, and the scroll asks for the rest.

One address answers both a reader arriving at the page and one arriving at its bottom.
"""

import uuid

from django.contrib.auth import get_user_model
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from fedi.models import FediActivity, FediFollower
from moviebuff.pagination import FEED_DEPTH, merge_newest_first, page_of
from movies.models import Movie, Watchlist


class WhatComesNextTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def test_the_rest_of_the_list_is_the_rest_of_this_list(self):
        request = self.factory.get("/dashboard/", {"tab": "watched"})

        _page, next_page_url = page_of(request, list(range(30)), 12)

        self.assertIn("tab=watched", next_page_url)
        self.assertIn("page=2", next_page_url)
        self.assertTrue(next_page_url.startswith("/dashboard/?"))

    def test_a_search_keeps_the_words_that_were_searched_for(self):
        request = self.factory.get("/search/", {"q": "le cercle rouge"})

        _page, next_page_url = page_of(request, list(range(30)), 10)

        # Written for a browser to follow: the space is encoded, the separator an ampersand, not an
        # entity.
        self.assertIn("q=le+cercle+rouge", next_page_url)
        self.assertNotIn("&amp;", next_page_url)

    def test_the_end_of_the_list_continues_nowhere(self):
        request = self.factory.get("/dashboard/", {"page": "3"})

        page, next_page_url = page_of(request, list(range(30)), 12)

        self.assertEqual(page.number, 3)
        self.assertEqual(next_page_url, "")

    def test_a_page_nobody_could_have_asked_for_is_the_last_one(self):
        request = self.factory.get("/dashboard/", {"page": "900"})

        page, next_page_url = page_of(request, list(range(30)), 12)

        self.assertEqual(page.number, 3)
        self.assertEqual(next_page_url, "")

    def test_a_feed_far_past_its_depth_reads_no_further_and_ends_on_its_last_page(self):
        class Stream(list):
            def __getitem__(self, index):
                self.read = index.stop
                return super().__getitem__(index)

        streams = [Stream({"at": n * 2 + side} for n in range(FEED_DEPTH)) for side in (0, 1)]
        request = self.factory.get("/network/", {"page": "1000000"})

        combined = merge_newest_first(streams, request, 20, key="at")
        page, next_page_url = page_of(request, combined, 20)

        self.assertEqual([stream.read for stream in streams], [FEED_DEPTH, FEED_DEPTH])
        self.assertEqual(len(combined), FEED_DEPTH)
        self.assertEqual(page.number, FEED_DEPTH // 20)
        self.assertEqual(page.object_list[-1]["at"], FEED_DEPTH)
        self.assertEqual(next_page_url, "")


class ScrollingAListTests(TestCase):
    """A grid of posters: the watchlist on a member's own page."""

    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.user = User.objects.create_user(username="alice", password="pwd")
        cls.url = reverse("actor", args=["alice"]) + "?tab=watchlist"
        for index in range(20):
            movie = Movie.objects.create(title=f"Movie {index}", overview="", tmdb_poster_path="")
            Watchlist.objects.create(user=cls.user, movie=movie)

    def setUp(self):
        self.client.force_login(self.user)

    def scroll(self, url):
        """Ask the way a reader reaching the bottom of the list asks."""
        return self.client.get(url, headers={"hx-request": "true"})

    def test_the_first_slice_says_where_the_rest_is(self):
        response = self.client.get(self.url)

        self.assertContains(response, "data-page-sentinel")
        self.assertContains(response, "page=2")

    def test_reaching_the_bottom_is_answered_with_entries_and_nothing_else(self):
        response = self.scroll(self.url + "&page=2")

        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertIn("Movie ", body)
        self.assertNotIn("<html", body)
        self.assertNotIn("navbar", body)

    def test_one_address_answers_both_readers(self):
        response = self.client.get(self.url)

        self.assertIn("HX-Request", response["Vary"])

    def test_the_end_of_the_list_asks_for_nothing_more(self):
        response = self.scroll(self.url + "&page=2")

        self.assertNotContains(response, "data-page-sentinel")

    def test_the_marker_says_what_it_is_in_every_state_it_can_be_in(self):
        # Whichever of the three the stylesheet shows, the link has words: a spinner alone announces
        # nothing.
        response = self.client.get(self.url)

        self.assertContains(response, "Show more")
        self.assertContains(response, "Loading more")
        self.assertContains(response, "Try again")

    def test_every_entry_is_named_so_the_same_one_cannot_arrive_twice(self):
        response = self.client.get(self.url)

        body = response.content.decode()
        self.assertEqual(body.count("data-item-key="), 12)


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class ScrollingAFeedTests(TestCase):
    """The other two shapes a list comes in: a feed of posts, and a list of accounts."""

    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.user = User.objects.create_user(username="alice", password="pwd")
        profile = cls.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        cls.actor = cls.user.fediactor
        cls.feed_url = reverse("actor", args=["alice"]) + "?tab=activity"
        for index in range(25):
            note_id = f"https://example.com/notes/{uuid.uuid4()}"
            payload = {
                "id": f"https://example.com/activity/{uuid.uuid4()}",
                "type": "Create",
                "actor": cls.actor.actor_id,
                "object": {
                    "id": note_id,
                    "type": "Note",
                    "content": f"Watched movie {index}.",
                },
            }
            FediActivity.objects.create(
                actor=cls.actor,
                ap_id=payload["id"],
                type="Create",
                visibility="public",
                payload=payload,
            )
            FediFollower.objects.create(
                actor=cls.actor,
                remote_actor_id=f"https://remote.example/users/fan{index}",
                state=FediFollower.ACCEPTED,
            )

    def scroll(self, url):
        return self.client.get(url, headers={"hx-request": "true"})

    def test_a_feed_hands_back_posts_and_the_way_to_more_of_them(self):
        response = self.scroll(self.feed_url + "&page=2")

        self.assertContains(response, 'role="article"')
        self.assertContains(response, "Watched movie")
        self.assertNotContains(response, "<html")
        self.assertNotContains(response, "data-page-sentinel")

    def test_a_feed_still_says_what_it_is_to_a_peer_asking_for_the_actor(self):
        response = self.client.get(self.feed_url)

        self.assertContains(response, "data-page-sentinel")
        self.assertIn("Accept", response["Vary"])
        self.assertIn("HX-Request", response["Vary"])

    def test_a_list_of_accounts_continues_inside_its_own_list(self):
        response = self.scroll(reverse("followers", args=["alice"]))

        self.assertContains(response, "account-row")
        self.assertNotContains(response, "<html")
        # The marker closing the list is an <li>, because the list it closes is a <ul>.
        self.assertContains(response, '<li class="page-sentinel')
