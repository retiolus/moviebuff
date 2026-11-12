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

    def found_either_way(self, q):
        """Yield what the words name beside the titles, then what ``@`` + the words lists.

        One reading of accounts by name: the @ only asks for the whole list.
        """
        for query in (q, f"@{q}"):
            with self.subTest(query=query):
                response = self.client.get(reverse("search"), {"q": query})
                rows = response.context["results" if query.startswith("@") else "accounts"]
                yield [account["handle"] for account in rows], response

    def test_a_member_is_found_by_handle(self):
        for found, response in self.found_either_way("alicewon"):
            self.assertEqual(found, ["@alicewonder@example.com"])
            self.assertContains(response, reverse("user_profile_legacy", args=["alicewonder"]))

    def test_a_member_is_found_by_name(self):
        for found, _ in self.found_either_way("liddell"):
            self.assertEqual(found, ["@alicewonder@example.com"])

    def test_a_member_who_asked_not_to_be_found_is_not_offered(self):
        profile = self.alice.userprofile
        profile.fedi_discoverable = False
        profile.save()

        for found, _ in self.found_either_way("liddell"):
            self.assertEqual(found, [])

    def test_a_member_who_asked_not_to_be_found_is_still_found_by_their_exact_handle(self):
        # As on Mastodon: whoever knows the address can reach them.
        profile = self.alice.userprofile
        profile.fedi_discoverable = False
        profile.save()

        for found, _ in self.found_either_way("AliceWonder"):
            self.assertEqual(found, ["@alicewonder@example.com"])

    def test_a_closed_account_is_not_offered(self):
        self.alice.is_active = False
        self.alice.save()

        for found, _ in self.found_either_way("liddell"):
            self.assertEqual(found, [])

    def test_two_letters_name_nobody(self):
        for found, _ in self.found_either_way("al"):
            self.assertEqual(found, [])

    def test_two_letters_find_the_account_with_exactly_that_handle(self):
        get_user_model().objects.create_user("al", password="pwd")

        for found, _ in self.found_either_way("al"):
            self.assertEqual(found, ["@al@example.com"])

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

        for found, response in self.found_either_way("thelazymoviegoer"):
            self.assertEqual(found, ["@thelazymoviegoer@moviebuff.social"])
            self.assertContains(
                response, reverse("remote_profile", args=["moviebuff.social", "thelazymoviegoer"])
            )

    def test_an_account_elsewhere_is_found_by_its_name(self):
        self.known_elsewhere("bob", name="Robert Liddell")

        for found, _ in self.found_either_way("liddell"):
            self.assertEqual(found, ["@alicewonder@example.com", "@bob@peer.example"])

    def test_members_here_come_before_accounts_elsewhere_and_three_at_most(self):
        for n in range(4):
            self.known_elsewhere(f"liddell{n}")

        found, _ = self.members("liddell")

        self.assertEqual(found[0], "@alicewonder@example.com")
        self.assertEqual(len(found), 3)

    def test_the_at_search_lists_them_all_an_exact_handle_first(self):
        for n in range(4):
            self.known_elsewhere(f"liddell{n}")
        self.known_elsewhere("liddell", host="zz.example")

        response = self.client.get(reverse("search"), {"q": "@liddell"})

        found = [account["handle"] for account in response.context["results"]]
        self.assertEqual(
            found,
            [
                "@liddell@zz.example",
                "@alicewonder@example.com",
                *(f"@liddell{n}@peer.example" for n in range(4)),
            ],
        )
