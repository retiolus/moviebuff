"""The bar names the site's places, and it is the only thing allowed to."""

import json

from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase
from django.urls import reverse

from moviebuff.navigation import PRIMARY_NAV_ITEMS, SHORTCUT_ITEMS, items_for


class OneListTests(TestCase):
    """Every list of destinations is drawn from the one in navigation.py."""

    def test_the_launcher_offers_what_the_bar_offers(self):
        # These were two hand-written lists that agreed until they did not: the
        # manifest went on naming a timeline the bar no longer had.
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
        self.user = get_user_model().objects.create_user(
            username="alice", password="pwd"
        )

    def bar_for(self, path, user):
        request = self.factory.get(path)
        request.user = user
        # Only ``url_name`` is read, and only for entries that claim a page
        # they do not link to.
        request.resolver_match = None
        return items_for(request)

    def test_a_guest_is_offered_what_a_guest_may_read(self):
        from django.contrib.auth.models import AnonymousUser

        keys = [item["key"] for item in self.bar_for("/local", AnonymousUser())]
        self.assertEqual(keys, ["feed"])

    def test_a_guest_feed_is_the_one_they_can_reach(self):
        from django.contrib.auth.models import AnonymousUser

        bar = self.bar_for("/local", AnonymousUser())
        self.assertEqual(bar[0]["url"], reverse("local_timeline"))

    def test_a_member_is_offered_their_own_page_and_their_own_feed(self):
        bar = self.bar_for("/local", self.user)
        self.assertEqual([item["key"] for item in bar], ["films", "feed"])
        self.assertEqual(bar[0]["url"], reverse("actor", args=["alice"]))
        self.assertEqual(bar[1]["url"], reverse("subscribed_timeline"))


class WhereAmITests(TestCase):
    """The bar lights only where it is telling the truth."""

    def setUp(self):
        self.factory = RequestFactory()
        self.user = get_user_model().objects.create_user(
            username="alice", password="pwd"
        )
        self.other = get_user_model().objects.create_user(
            username="bob", password="pwd"
        )

    def bar_for(self, path, url_name=None):
        request = self.factory.get(path)
        request.user = self.user
        request.resolver_match = type("M", (), {"url_name": url_name})()
        return {item["key"]: item["current"] for item in items_for(request)}

    def test_your_own_page_lights_your_own_entry(self):
        current = self.bar_for(reverse("actor", args=["alice"]), "actor")
        self.assertTrue(current["films"])

    def test_somebody_else_page_lights_nothing(self):
        # The entry links away from this page, and saying it is current would
        # be the bar claiming whose account this is.
        current = self.bar_for(reverse("actor", args=["bob"]), "actor")
        self.assertFalse(current["films"])
        self.assertFalse(current["feed"])

    def test_either_scope_of_the_feed_lights_the_feed(self):
        for path, url_name in (
            (reverse("subscribed_timeline"), "subscribed_timeline"),
            (reverse("local_timeline"), "local_timeline"),
        ):
            with self.subTest(path=path):
                self.assertTrue(self.bar_for(path, url_name)["feed"])

    def test_a_page_the_bar_cannot_name_lights_nothing(self):
        current = self.bar_for("/movies/details/1/", "movie_details")
        self.assertFalse(any(current.values()))
