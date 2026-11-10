"""The hashtags tab: hiding and showing a hashtag, and what it says is in use lately."""

from unittest.mock import patch

from django.contrib.messages import get_messages
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse

from fedi.models import FediActivity, FediHiddenHashtag, FediRemoteActivity, FediRemoteActor
from moderation.models import Capability, ModerationAction
from moderation.selectors_hashtags import SCANNED, used_lately

from .harness import a_member, a_role, staff
from .test_held import a_recipient

Kind = ModerationAction.Kind


def posts_filed_under(*framed: str) -> None:
    """Leave posts, here and elsewhere, as ``framed`` says they are filed (space-framed keys)."""
    actor = a_recipient("ana")
    peer = FediRemoteActor.objects.create(
        id="https://peer.example/users/p", username="p", host="peer.example"
    )
    for n, tags in enumerate(framed):
        FediActivity.objects.bulk_create(
            [
                FediActivity(
                    actor=actor, ap_id=f"https://example.com/a/{n}", payload={}, hashtags=tags
                )
            ]
        )
        FediRemoteActivity.objects.bulk_create(
            [
                FediRemoteActivity(
                    remote_actor=peer,
                    ap_id=f"https://peer.example/a/{n}",
                    payload={},
                    hashtags=tags,
                )
            ]
        )


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class HashtagTestCase(TestCase):
    def setUp(self):
        cache.clear()
        self.mod = staff("mod", a_role("Tags", 10, Capability.MANAGE_TAXONOMIES))
        self.client.force_login(self.mod)
        self.url = reverse("moderation_hashtags")

    def messages(self, response) -> list[str]:
        return [str(message) for message in get_messages(response.wsgi_request)]


class HashtagAccessTests(HashtagTestCase):
    def test_somebody_outside_the_staff_is_told_nothing_is_here(self):
        self.client.force_login(a_member("stranger"))

        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.assertEqual(self.client.post(self.url, {"name": "x"}).status_code, 404)
        self.assertEqual(
            self.client.post(reverse("moderation_hashtag_show"), {"name": "x"}).status_code, 404
        )

    def test_a_moderator_without_the_capability_is_refused(self):
        self.client.force_login(staff("lurker", a_role("Log", 5, Capability.VIEW_AUDIT_LOG)))

        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.client.post(self.url, {"name": "x"}).status_code, 403)
        self.assertEqual(
            self.client.post(reverse("moderation_hashtag_show"), {"name": "x"}).status_code, 403
        )

    def test_showing_again_is_not_done_by_a_plain_visit(self):
        self.assertEqual(self.client.get(reverse("moderation_hashtag_show")).status_code, 405)

    def test_the_tab_is_offered_to_whoever_hides_hashtags_only(self):
        self.assertContains(self.client.get(self.url), f'href="{self.url}"')
        self.client.force_login(staff("rep", a_role("Rep", 5, Capability.MANAGE_REPORTS)))
        self.assertNotContains(self.client.get(reverse("moderation_held")), f'href="{self.url}"')


class HidingTests(HashtagTestCase):
    def test_a_hashtag_typed_with_or_without_the_sign_is_hidden_by_its_key_and_logged(self):
        with patch("moderation.services.hashtags.hide_hashtag", return_value=True) as hide:
            response = self.client.post(self.url, {"name": "  #Épisode "})

        self.assertRedirects(response, self.url, fetch_redirect_response=False)
        hide.assert_called_once_with("épisode")
        line = ModerationAction.objects.get(kind=Kind.HASHTAG_HIDDEN)
        self.assertEqual((line.by, line.target_label), (self.mod, "#épisode"))
        self.assertEqual(self.messages(response), ["#épisode is hidden now."])

    def test_hiding_what_is_hidden_already_says_so_and_logs_nothing(self):
        with patch("moderation.services.hashtags.hide_hashtag", return_value=False):
            response = self.client.post(self.url, {"name": "spam"})

        self.assertFalse(ModerationAction.objects.exists())
        self.assertEqual(self.messages(response), ["#spam was hidden already."])

    def test_what_is_no_hashtag_is_refused_next_to_the_field(self):
        for typed in ["two words", "a#b", "#", "x" * 150]:
            with (
                self.subTest(typed=typed),
                patch("moderation.services.hashtags.hide_hashtag") as hide,
            ):
                response = self.client.post(self.url, {"name": typed})

                self.assertEqual(response.status_code, 400)
                self.assertTrue(response.context["form"].errors["name"])
                hide.assert_not_called()
        self.assertFalse(ModerationAction.objects.exists())

    def test_a_hashtag_is_shown_again_and_logged(self):
        with patch("moderation.services.hashtags.show_hashtag", return_value=True) as show:
            response = self.client.post(reverse("moderation_hashtag_show"), {"name": "spam"})

        self.assertRedirects(response, self.url, fetch_redirect_response=False)
        show.assert_called_once_with("spam")
        line = ModerationAction.objects.get(kind=Kind.HASHTAG_SHOWN)
        self.assertEqual(line.target_label, "#spam")
        self.assertEqual(self.messages(response), ["#spam is shown again."])

    def test_showing_what_was_not_hidden_logs_nothing(self):
        with patch("moderation.services.hashtags.show_hashtag", return_value=False):
            response = self.client.post(reverse("moderation_hashtag_show"), {"name": "spam"})

        self.assertFalse(ModerationAction.objects.exists())
        self.assertEqual(self.messages(response), ["#spam was not hidden."])

    def test_both_changes_read_in_the_log(self):
        with patch("moderation.services.hashtags.hide_hashtag", return_value=True):
            self.client.post(self.url, {"name": "spam"})
        with patch("moderation.services.hashtags.show_hashtag", return_value=True):
            self.client.post(reverse("moderation_hashtag_show"), {"name": "spam"})
        self.client.force_login(staff("reader", a_role("Readers", 60, Capability.VIEW_AUDIT_LOG)))

        page = self.client.get(reverse("moderation_log"), {"group": "held"})

        self.assertContains(page, "hid the hashtag")
        self.assertContains(page, "showed the hashtag")
        self.assertContains(page, "#spam")

    def test_the_page_lists_the_hidden_ones_and_warns_about_our_own(self):
        FediHiddenHashtag.objects.create(key="spam")
        FediHiddenHashtag.objects.create(key="ads")

        page = self.client.get(self.url)

        self.assertEqual([row.key for row in page.context["hidden"]], ["ads", "spam"])
        self.assertContains(page, "empties its page")
        self.assertContains(page, "Unhide")

    def test_the_page_says_what_search_does_with_a_hidden_hashtag(self):
        FediHiddenHashtag.objects.create(key="spam")

        page = self.client.get(self.url)
        searched = self.client.get(reverse("search"), {"q": "#spam"})

        self.assertRedirects(
            searched, reverse("tag_timeline", args=["spam"]), fetch_redirect_response=False
        )
        self.assertContains(page, "searching for it leads to that page")
        self.assertNotContains(page, "search no longer leads to it")


class UsedLatelyTests(HashtagTestCase):
    def test_the_hashtags_are_counted_over_the_posts_here_and_elsewhere(self):
        posts_filed_under(" movie watched ", " movie ", " movie rated ", "")

        self.assertEqual(used_lately(), [("movie", 6), ("rated", 2), ("watched", 2)])

    def test_a_hidden_hashtag_is_left_out(self):
        posts_filed_under(" movie spam ", " spam ")
        FediHiddenHashtag.objects.create(key="spam")

        page = self.client.get(self.url)

        self.assertEqual(page.context["lately"], [("movie", 2)])
        self.assertContains(page, 'name="name" value="movie"')

    def test_the_count_is_kept_ten_minutes_but_hiding_shows_at_once(self):
        posts_filed_under(" movie ")
        self.assertEqual(used_lately(), [("movie", 2)])
        FediActivity.objects.bulk_create(
            [
                FediActivity(
                    actor=a_recipient("ana"),
                    ap_id="https://example.com/a/x",
                    payload={},
                    hashtags=" movie ",
                )
            ]
        )

        self.assertEqual(used_lately(), [("movie", 2)])
        FediHiddenHashtag.objects.create(key="movie")
        self.assertEqual(used_lately(), [])
        FediHiddenHashtag.objects.all().delete()
        cache.clear()
        self.assertEqual(used_lately(), [("movie", 3)])

    def test_only_the_latest_rows_of_each_table_are_read(self):
        posts_filed_under(" old ")
        FediActivity.objects.bulk_create(
            [
                FediActivity(
                    actor=a_recipient("ana"),
                    ap_id="https://example.com/a/n",
                    payload={},
                    hashtags=" fresh ",
                )
            ]
        )

        with patch("moderation.selectors_hashtags.SCANNED", 1):
            lately = dict(used_lately())

        self.assertEqual(lately, {"fresh": 1, "old": 1})
        self.assertGreater(SCANNED, 1)
