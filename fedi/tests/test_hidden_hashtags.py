"""A hashtag the moderators hid still has its page here, and the page lists nothing."""

import uuid

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse

from fedi.models import FediActivity, FediHiddenHashtag
from fedi.services.hashtags import hidden_hashtags, hide_hashtag, show_hashtag

NOT_LISTED = "This hashtag is not listed on this server."


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class HiddenHashtagTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        user = get_user_model().objects.create_user(username="alice", password="pwd")
        profile = user.userprofile
        profile.fedi_enabled = True
        profile.save()
        self.note_id = f"https://example.com/notes/{uuid.uuid4()}"
        payload = {
            "id": f"https://example.com/activity/{uuid.uuid4()}",
            "type": "Create",
            "actor": user.fediactor.actor_id,
            "object": {
                "id": self.note_id,
                "type": "Note",
                "content": "watched it twice",
                "tag": [
                    {"type": "Movie", "name": "Gladiator", "href": "https://example.com/movies/1"},
                    {"type": "Hashtag", "name": "#Spam", "href": "https://example.com/tags/spam"},
                ],
            },
        }
        FediActivity.objects.create(
            actor=user.fediactor,
            ap_id=payload["id"],
            type="Create",
            payload=payload,
            visibility="public",
        )

    def page(self):
        return self.client.get(reverse("tag_timeline", args=["spam"]))

    def card(self):
        return f'data-item-key="{self.note_id}"'

    def hide(self, key):
        with self.captureOnCommitCallbacks(execute=True):
            return hide_hashtag(key)

    def show(self, key):
        with self.captureOnCommitCallbacks(execute=True):
            return show_hashtag(key)

    def test_a_hidden_hashtag_page_answers_and_lists_nothing(self):
        self.assertContains(self.page(), self.card())

        self.assertTrue(self.hide("#SPAM"))

        page = self.page()
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, NOT_LISTED)
        self.assertNotContains(page, self.card())
        self.assertNotContains(page, "Nothing has been filed under this word yet.")

    def test_shown_again_it_lists_what_it_did(self):
        self.hide("spam")
        self.page()

        self.assertTrue(self.show("Spam"))

        page = self.page()
        self.assertContains(page, self.card())
        self.assertNotContains(page, NOT_LISTED)

    def test_hiding_is_keyed_as_hashtags_are_filed(self):
        self.assertTrue(self.hide("＃ＳＰＡＭ"))
        self.assertFalse(self.hide("spam"))

        self.assertEqual(list(FediHiddenHashtag.objects.values_list("key", flat=True)), ["spam"])

    def test_nothing_that_cannot_be_a_hashtag_is_hidden(self):
        for key in ("", "#", "two words", "x" * 101):
            with self.subTest(key=key):
                self.assertFalse(self.hide(key))
        self.assertFalse(self.show("never hidden"))
        self.assertFalse(self.show("spam"))
        self.assertFalse(FediHiddenHashtag.objects.exists())

    def test_the_cached_keys_are_forgotten_once_a_write_commits(self):
        self.assertEqual(hidden_hashtags(), frozenset())

        self.hide("spam")
        self.assertEqual(hidden_hashtags(), {"spam"})

        self.show("spam")
        self.assertEqual(hidden_hashtags(), frozenset())

    def test_the_keys_are_read_from_the_cache_between_writes(self):
        hidden_hashtags()

        with self.assertNumQueries(0):
            hidden_hashtags()
