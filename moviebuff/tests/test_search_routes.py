"""Words in the search box that are not a title go where they belong."""

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse

from fedi.models import FediRemoteActor


class HashtagSearchTests(TestCase):
    """A ``#word`` is what posts are filed under, and opens that page."""

    def setUp(self):
        # Only a member's request may reach out (moviebuff.throttle.may_reach_out).
        self.client.force_login(get_user_model().objects.create_user(username="signed_in_reader"))
        cache.clear()

    def ask(self, query):
        with patch("moviebuff.catalogue_search.TMDbConnector") as connector:
            response = self.client.get(reverse("search"), {"q": query})
        return response, connector

    def test_a_hashtag_opens_what_is_filed_under_it(self):
        response, connector = self.ask("#Movie")

        self.assertRedirects(
            response, reverse("tag_timeline", args=["movie"]), fetch_redirect_response=False
        )
        connector.assert_not_called()

    def test_a_hash_followed_by_several_words_is_searched_for(self):
        response, connector = self.ask("#1 cheerleader camp")

        self.assertEqual(response.status_code, 200)
        connector.return_value.search_page.assert_called()

    def test_a_hash_alone_is_searched_for(self):
        response, _ = self.ask("#")

        self.assertEqual(response.status_code, 200)


@override_settings(ACTIVITYPUB_DOMAIN="https://example.com")
class AccountByNameTests(TestCase):
    """An account typed without the @ is named beside the titles."""

    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.alice = User.objects.create_user("alicewonder", password="pwd")
        profile = cls.alice.userprofile
        profile.display_name = "Alice Liddell"
        profile.save()

    def setUp(self):
        patcher = patch("moviebuff.catalogue_search.TMDbConnector")
        connector = patcher.start().return_value
        self.addCleanup(patcher.stop)
        connector.search_page.return_value = {"results": [], "total_pages": 1, "total_results": 0}

    def members(self, q, **params):
        response = self.client.get(reverse("search"), {"q": q, **params})
        return [account["handle"] for account in response.context["accounts"]], response

    def test_a_member_is_found_by_handle(self):
        found, response = self.members("alicewon")

        self.assertEqual(found, ["@alicewonder@example.com"])
        self.assertContains(response, reverse("user_profile_legacy", args=["alicewonder"]))

    def test_a_member_is_found_by_name(self):
        found, _ = self.members("liddell")

        self.assertEqual(found, ["@alicewonder@example.com"])

    def test_a_member_who_asked_not_to_be_found_is_not_offered(self):
        profile = self.alice.userprofile
        profile.fedi_discoverable = False
        profile.save()

        found, _ = self.members("liddell")

        self.assertEqual(found, [])

    def test_a_closed_account_is_not_offered(self):
        self.alice.is_active = False
        self.alice.save()

        found, _ = self.members("liddell")

        self.assertEqual(found, [])

    def test_two_letters_name_nobody(self):
        found, _ = self.members("al")

        self.assertEqual(found, [])

    def test_a_search_narrowed_to_films_names_nobody(self):
        found, _ = self.members("liddell", type="movie")

        self.assertEqual(found, [])

    def test_the_way_to_every_account_is_offered(self):
        _, response = self.members("liddell")

        self.assertContains(response, f"{reverse('search')}?q=@liddell")

    def known_elsewhere(self, username, host="peer.example", name=""):
        return FediRemoteActor.objects.create(
            id=f"https://{host}/users/{username}",
            username=username,
            display_name=name,
            host=host,
        )

    def test_an_account_elsewhere_this_server_knows_is_named(self):
        self.known_elsewhere("thelazymoviegoer", host="moviebuff.social")

        found, response = self.members("thelazymoviegoer")

        self.assertEqual(found, ["@thelazymoviegoer@moviebuff.social"])
        self.assertContains(
            response, reverse("remote_profile", args=["moviebuff.social", "thelazymoviegoer"])
        )

    def test_an_account_elsewhere_is_found_by_its_name(self):
        self.known_elsewhere("bob", name="Robert Liddell")

        found, _ = self.members("liddell")

        self.assertEqual(found, ["@alicewonder@example.com", "@bob@peer.example"])

    def test_members_here_come_before_accounts_elsewhere_and_three_at_most(self):
        for n in range(4):
            self.known_elsewhere(f"liddell{n}")

        found, _ = self.members("liddell")

        self.assertEqual(found[0], "@alicewonder@example.com")
        self.assertEqual(len(found), 3)
