"""A profile that moves is a profile every follower has to be told about."""

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from fedi.actors.document import actor_document
from fedi.models import FediActivity, FediDelivery, FediFollower


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class ProfileUpdateTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username="alice", password="pwd")
        cls.profile = cls.user.userprofile
        cls.profile.fedi_enabled = True
        cls.profile.save()

    def setUp(self):
        self.delay = patch("fedi.tasks.deliver_activity.delay").start()
        self.addCleanup(patch.stopall)

    def follower(self):
        return FediFollower.objects.create(
            actor=self.user.fediactor,
            remote_actor_id="https://remote.example/users/bob",
            inbox="https://remote.example/users/bob/inbox",
            state=FediFollower.ACCEPTED,
        )

    def updates(self):
        return FediActivity.objects.filter(actor=self.user.fediactor, type="Update")

    def test_a_new_name_reaches_a_follower(self):
        self.follower()

        self.profile.display_name = "Alice B."
        self.profile.save(update_fields=["display_name"])

        update = self.updates().get()
        self.assertEqual(update.payload["object"]["name"], "Alice B.")
        self.assertEqual(update.payload["actor"], self.user.fediactor.actor_id)
        self.assertEqual(FediDelivery.objects.filter(activity=update).count(), 1)
        self.delay.assert_called_once()

    def test_a_new_picture_reaches_a_follower(self):
        self.follower()

        self.profile.avatar_url = "https://gravatar.example/avatar/abc"
        self.profile.save(update_fields=["avatar_url"])

        update = self.updates().get()
        self.assertEqual(
            update.payload["object"]["icon"]["url"], "https://gravatar.example/avatar/abc"
        )

    def test_the_whole_profile_travels_not_the_part_that_moved(self):
        self.follower()
        self.profile.summary = "Noir."
        self.profile.save(update_fields=["summary"])

        carried = self.updates().get().payload["object"]

        # An Update replaces the object it names, so anything left out of it is
        # something the peer would drop.
        expected = actor_document(self.user)
        expected.pop("@context")
        self.assertEqual(carried, expected)

    def test_the_update_is_addressed_to_the_public_and_to_the_followers(self):
        self.follower()

        self.profile.display_name = "Alice B."
        self.profile.save(update_fields=["display_name"])

        payload = self.updates().get().payload
        self.assertIn("https://www.w3.org/ns/activitystreams#Public", payload["to"])
        self.assertIn(self.user.fediactor.followers_url, payload["cc"])
        self.assertIn("https://www.w3.org/ns/activitystreams", payload["@context"])
        # The context belongs to the activity; the object inside does not carry
        # a second copy of it.
        self.assertNotIn("@context", payload["object"])

    def test_something_that_never_left_this_server_tells_nobody(self):
        self.follower()

        self.profile.language = "fr"
        self.profile.save(update_fields=["language"])

        self.assertFalse(self.updates().exists())

    def test_an_account_nobody_follows_writes_nothing(self):
        self.profile.display_name = "Alice B."
        self.profile.save(update_fields=["display_name"])

        self.assertFalse(self.updates().exists())

    def test_an_account_that_does_not_federate_says_nothing(self):
        self.follower()
        self.profile.fedi_enabled = False
        self.profile.save(update_fields=["fedi_enabled"])

        self.profile.display_name = "Alice B."
        self.profile.save(update_fields=["display_name"])

        self.assertFalse(self.updates().exists())

    def test_a_pending_follower_is_not_delivered_to(self):
        follower = self.follower()
        follower.state = FediFollower.PENDING
        follower.save(update_fields=["state"])

        self.profile.display_name = "Alice B."
        self.profile.save(update_fields=["display_name"])

        self.assertFalse(self.updates().exists())

    def test_a_save_that_names_no_column_is_taken_as_touching_any(self):
        self.follower()

        self.profile.display_name = "Alice B."
        self.profile.save()

        self.assertEqual(self.updates().get().payload["object"]["name"], "Alice B.")
