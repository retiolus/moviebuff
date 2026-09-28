"""Words in the search box that are not a title go where they belong."""

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse


class HashtagSearchTests(TestCase):
    """A ``#word`` is what posts are filed under, and opens that page."""

    def setUp(self):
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


class MemberByNameTests(TestCase):
    """A member typed without the @ is named beside the titles."""

    def setUp(self):
        cache.clear()
        User = get_user_model()
        self.alice = User.objects.create_user("alicewonder", password="pwd")
        profile = self.alice.userprofile
        profile.display_name = "Alice Liddell"
        profile.save()
        patcher = patch("moviebuff.catalogue_search.TMDbConnector")
        connector = patcher.start().return_value
        self.addCleanup(patcher.stop)
        connector.search_page.return_value = {"results": [], "total_pages": 1, "total_results": 0}

    def members(self, q, **params):
        response = self.client.get(reverse("search"), {"q": q, **params})
        return [member.username for member in response.context["members"]], response

    def test_a_member_is_found_by_handle(self):
        found, response = self.members("alicewon")

        self.assertEqual(found, ["alicewonder"])
        self.assertContains(response, reverse("user_profile_legacy", args=["alicewonder"]))

    def test_a_member_is_found_by_name(self):
        found, _ = self.members("liddell")

        self.assertEqual(found, ["alicewonder"])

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
