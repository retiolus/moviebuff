"""Which media types name an ActivityStreams document, wherever one is read."""

from django.contrib.auth import get_user_model
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings

from fedi.models import FediInboxActivity
from fedi.utils import is_activitypub_media_type
from fedi.views import inbox


class ActivityPubMediaTypeTests(SimpleTestCase):
    def test_both_spellings_activitypub_makes_equivalent_are_read(self):
        for value in (
            "application/activity+json",
            "application/activity+json; charset=utf-8",
            'application/ld+json; profile="https://www.w3.org/ns/activitystreams"',
            'Application/LD+JSON; Profile="https://www.w3.org/ns/activitystreams"',
            'application/ld+json; profile="https://www.w3.org/ns/activitystreams https://w3id.org/security/v1"',
        ):
            with self.subTest(value=value):
                self.assertTrue(is_activitypub_media_type(value))

    def test_json_that_does_not_say_it_is_activitystreams_is_not(self):
        for value in (
            "",
            "application/json",
            "application/ld+json",
            'application/ld+json; profile="https://example.com/other"',
            "text/html",
        ):
            with self.subTest(value=value):
                self.assertFalse(is_activitypub_media_type(value))


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class InboxMediaTypeTests(TestCase):
    def test_inbox_turns_away_plain_json_before_reading_it(self):
        get_user_model().objects.create_user(username="alice", password="pwd")
        request = RequestFactory().post(
            "/users/alice/inbox", b"{}", content_type="application/json"
        )

        response = inbox(request, "alice")

        self.assertEqual(response.status_code, 415)
        self.assertFalse(FediInboxActivity.objects.exists())
