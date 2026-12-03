"""The bar names the site's places, and it is the only thing allowed to."""

import json
import re

from django.contrib.auth import get_user_model
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from moviebuff.navigation import PRIMARY_NAV_ITEMS, SHORTCUT_ITEMS, items_for

TABBAR = re.compile(r'<nav class="[^"]*app-tabbar[^"]*".*?</nav>', re.DOTALL)
TAB_LINK = re.compile(r'<a class="app-tabbar-link([^"]*)" href="([^"]+)"')


class OneListTests(SimpleTestCase):
    """Every list of destinations is drawn from the one in navigation.py."""

    def test_the_launcher_offers_what_the_bar_offers(self):
        payload = json.loads(self.client.get(reverse("manifest")).content)
        offered = {shortcut["url"] for shortcut in payload["shortcuts"]}
        for item in SHORTCUT_ITEMS:
            self.assertIn(reverse(item["url_name"]), offered)

    def test_every_shortcut_stands_for_a_section_of_the_bar(self):
        sections = {item.key for item in PRIMARY_NAV_ITEMS}
        for item in SHORTCUT_ITEMS:
            self.assertIn(item["key"], sections)


class WhoSeesWhatTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.user = get_user_model().objects.create_user(username="alice", password="pwd")

    def bar_for(self, path, user):
        request = self.factory.get(path)
        request.user = user
        request.resolver_match = None
        return items_for(request)

    def test_a_guest_is_offered_what_a_guest_may_read(self):
        from django.contrib.auth.models import AnonymousUser

        keys = [item["key"] for item in self.bar_for("/local", AnonymousUser())]
        self.assertEqual(keys, ["feed"])

    def test_a_guest_feed_is_the_one_they_can_reach(self):
        from django.contrib.auth.models import AnonymousUser

        bar = self.bar_for("/local", AnonymousUser())
        feed = next(item for item in bar if item["key"] == "feed")
        self.assertEqual(feed["url"], reverse("local_timeline"))

    def test_a_member_is_offered_their_page_what_is_next_their_feed_and_what_happened(self):
        bar = self.bar_for("/local", self.user)
        self.assertEqual(
            [item["key"] for item in bar], ["library", "up_next", "feed", "notifications"]
        )
        self.assertEqual(bar[0]["url"], reverse("actor", args=["alice"]))
        feed = next(item for item in bar if item["key"] == "feed")
        self.assertEqual(feed["url"], reverse("subscribed_timeline"))

    def test_a_guest_is_told_of_nothing_that_happened(self):
        from django.contrib.auth.models import AnonymousUser

        keys = [item["key"] for item in self.bar_for("/local", AnonymousUser())]
        self.assertNotIn("notifications", keys)

    def test_an_entry_with_nothing_waiting_carries_no_count(self):
        bar = self.bar_for("/local", self.user)
        self.assertEqual([item["badge"] for item in bar], [0, 0, 0, 0])

    def test_a_count_past_a_hundred_stops_being_a_number(self):
        from django.utils import timezone

        from notifications.models import Notification

        now = timezone.now()
        Notification.objects.bulk_create(
            Notification(
                recipient=self.user,
                kind=Notification.LIKE,
                ap_id=f"https://peer.example/likes/{index}",
                actor_id="https://peer.example/users/bob",
                object_id=f"https://example.com/notes/{index}",
                group_key=f"like:{index}",
                group_opened_at=now,
            )
            for index in range(101)
        )

        waiting = next(
            item for item in self.bar_for("/local", self.user) if item["key"] == "notifications"
        )
        self.assertEqual(waiting["badge"], 101)
        self.assertEqual(waiting["badge_label"], "99+")


class WhereAmITests(TestCase):
    """The bar lights only where it is telling the truth."""

    def setUp(self):
        self.factory = RequestFactory()
        self.user = get_user_model().objects.create_user(username="alice", password="pwd")
        self.other = get_user_model().objects.create_user(username="bob", password="pwd")

    def bar_for(self, path, url_name=None):
        request = self.factory.get(path)
        request.user = self.user
        request.resolver_match = type("M", (), {"url_name": url_name})()
        return {item["key"]: item["current"] for item in items_for(request)}

    def test_your_own_page_lights_your_own_entry(self):
        current = self.bar_for(reverse("actor", args=["alice"]), "actor")
        self.assertTrue(current["library"])

    def test_somebody_else_page_lights_nothing(self):
        # The entry links away: calling it current would claim whose account this is.
        current = self.bar_for(reverse("actor", args=["bob"]), "actor")
        self.assertFalse(current["library"])
        self.assertFalse(current["feed"])

    def test_any_scope_of_the_feed_lights_the_feed(self):
        for path, url_name in (
            (reverse("subscribed_timeline"), "subscribed_timeline"),
            (reverse("local_timeline"), "local_timeline"),
            (reverse("network_timeline"), "network_timeline"),
        ):
            with self.subTest(path=path):
                self.assertTrue(self.bar_for(path, url_name)["feed"])

    def test_a_page_the_bar_cannot_name_lights_nothing(self):
        current = self.bar_for("/movies/details/1/", "movie_details")
        self.assertFalse(any(current.values()))


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class TabBarTests(TestCase):
    """On a phone the destinations are along the bottom, and nowhere else."""

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username="alice", password="pwd")

    def tabs(self, path):
        body = self.client.get(path).content.decode()
        bar = TABBAR.search(body)
        return TAB_LINK.findall(bar.group(0) if bar else "")

    def test_the_tab_bar_offers_what_the_bar_offers(self):
        self.client.force_login(self.user)
        request = RequestFactory().get(reverse("search"))
        request.user = self.user
        request.resolver_match = None
        expected = [item["url"] for item in items_for(request)]
        self.assertEqual([url for _, url in self.tabs(reverse("search"))], expected)

    def test_a_guest_is_given_the_bottom_bar_too(self):
        # On a phone this is the only thing telling a guest they may read the feed.
        self.assertEqual(
            [url for _, url in self.tabs(reverse("local_timeline"))],
            [reverse("local_timeline")],
        )

    def test_the_search_page_is_offered_where_the_field_does_not_fit(self):
        link = f'<a class="app-navbar-search-link" href="{reverse("search")}">'
        self.assertContains(self.client.get(reverse("local_timeline")), link)
        self.client.force_login(self.user)
        self.assertContains(self.client.get(reverse("local_timeline")), link)

    def test_the_tab_being_read_is_the_one_that_lights(self):
        self.client.force_login(self.user)
        lit = [
            url for classes, url in self.tabs(reverse("subscribed_timeline")) if "active" in classes
        ]
        self.assertEqual(lit, [reverse("subscribed_timeline")])

    def test_nothing_has_to_be_opened_to_reach_a_destination(self):
        self.client.force_login(self.user)
        body = self.client.get(reverse("search")).content.decode()
        self.assertNotIn("navbar-toggler", body)
        self.assertNotIn("navbar-collapse", body)

    def test_a_destination_is_offered_once(self):
        # One of the two lists is always display: none, so only the link count can be checked here.
        self.client.force_login(self.user)
        body = self.client.get(reverse("search")).content.decode()
        top = re.search(r'<ul class="navbar-nav([^"]*)"', body)
        self.assertIsNotNone(top, "the bar at the top lost its list of entries")
        self.assertIn("d-none", top.group(1))
        self.assertIn("d-lg-flex", top.group(1))
        self.assertIn("d-lg-none", TABBAR.search(body).group(0))


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class WhatIsWaitingTests(TestCase):
    """The count the bar carries, on both the wide bar and the thumb's one."""

    @classmethod
    def setUpTestData(cls):
        from notifications.tests.harness import a_member, a_peer, a_post

        cls.alice = a_member("alice")
        cls.note = a_post(cls.alice)
        cls.bob = a_peer("https://peer.example/users/bob")

    def a_like(self):
        from notifications.services import reacted, remote_brief

        reacted("Like", self.note, remote_brief(self.bob), ap_id="https://peer.example/likes/1")

    def test_the_count_is_drawn_in_both_bars(self):
        self.a_like()
        self.client.force_login(self.alice)

        response = self.client.get(reverse("local_timeline"))

        self.assertContains(response, '<span id="nav-badge-notifications" class="app-nav-badge">')
        self.assertContains(
            response, '<span id="tab-badge-notifications" class="app-tabbar-badge">'
        )

    def test_an_empty_count_is_hidden_and_not_absent(self):
        # Present either way: the refresh swaps it by id, and an absent element has nowhere to land.
        self.client.force_login(self.alice)

        response = self.client.get(reverse("local_timeline"))

        self.assertContains(
            response, '<span id="nav-badge-notifications" class="app-nav-badge d-none">'
        )

    def test_the_count_is_emptied_once_the_page_has_been_opened(self):
        self.a_like()
        self.client.force_login(self.alice)
        self.client.get(reverse("notifications"))

        response = self.client.get(reverse("local_timeline"))

        self.assertContains(
            response, '<span id="nav-badge-notifications" class="app-nav-badge d-none">'
        )

    def test_a_guest_is_offered_no_entry_at_all(self):
        response = self.client.get(reverse("local_timeline"))

        self.assertNotContains(response, reverse("notifications"))

    def test_a_guest_is_asked_to_poll_nothing(self):
        response = self.client.get(reverse("local_timeline"))

        self.assertNotContains(response, reverse("notification_count"))
