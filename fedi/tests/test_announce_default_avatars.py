"""Members without a picture tell their followers, once, of the mark they now go out with."""

import json
from io import StringIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase, override_settings

from fedi.models import FediActivity, FediDelivery, FediFollower
from users.models import Restriction

STAND_IN = "https://example.com/static/img/avatar-default.png"


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class AnnounceDefaultAvatarsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.alice = cls.member("alice")
        cls.member("bob", avatar_url="https://example.com/bob.png")
        cls.member("carol", followed=False)
        cls.member("dave", restriction=Restriction.SUSPENDED)
        cls.member("erin", fedi_enabled=False)
        User.objects.create_user(username="nobody", password="pwd")

    @classmethod
    def member(cls, name, *, followed=True, **profile_fields):
        user = get_user_model().objects.create_user(username=name, password="pwd")
        profile = user.userprofile
        profile.fedi_enabled = True
        for field, value in profile_fields.items():
            setattr(profile, field, value)
        profile.save()
        if followed:
            FediFollower.objects.create(
                actor=user.fediactor,
                remote_actor_id=f"https://remote.example/users/fan-of-{name}",
                inbox=f"https://remote.example/users/fan-of-{name}/inbox",
                state=FediFollower.ACCEPTED,
            )
        return user

    def setUp(self):
        self.delay = patch("fedi.tasks.deliver_activity.delay").start()
        self.addCleanup(patch.stopall)

    def run_command(self, *args):
        out = StringIO()
        call_command("announce_default_avatars", *args, stdout=out)
        return json.loads(out.getvalue())

    def updates(self):
        return FediActivity.objects.filter(type="Update")

    def test_a_dry_run_names_who_would_be_told_and_sends_nothing(self):
        said = self.run_command("--dry-run")

        self.assertEqual(said, {"would_announce": 1, "accounts": ["alice"]})
        self.assertFalse(self.updates().exists())
        self.assertFalse(FediDelivery.objects.exists())

    def test_only_a_member_without_a_picture_with_someone_to_tell_is_told(self):
        said = self.run_command()

        self.assertEqual(said, {"announced": 1, "deliveries": 1})
        update = self.updates().get()
        self.assertEqual(update.actor, self.alice.fediactor)
        self.assertEqual(update.payload["object"]["icon"]["url"], STAND_IN)
        self.assertEqual(FediDelivery.objects.get().activity, update)

    def test_a_second_run_tells_nobody_again(self):
        self.run_command()

        said = self.run_command()

        self.assertEqual(said, {"announced": 0, "deliveries": 0})
        self.assertEqual(self.updates().count(), 1)

    def test_a_member_told_without_a_picture_before_is_told_of_the_mark(self):
        # A profile change before the mark existed went out with no picture.
        FediActivity.objects.create(
            actor=self.alice.fediactor,
            ap_id="https://example.com/activities/old",
            type="Update",
            payload={"object": {"id": self.alice.fediactor.actor_id, "type": "Person"}},
        )

        self.assertEqual(self.run_command("--dry-run")["accounts"], ["alice"])
