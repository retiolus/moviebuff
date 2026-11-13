"""Accounts that follow or are followed are kept, for the account search to find."""

import json
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase, override_settings

from fedi.models import FediFollower, FediFollowing, FediRemoteActor
from notifications.tests.harness import a_member

KNOWN = "https://peer.example/users/known"
UNREAD = "https://peer.example/users/unread"


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class RememberFollowAccountsTests(TestCase):
    def test_only_the_accounts_elsewhere_not_kept_yet_are_read(self):
        alice, bob = a_member("alice").fediactor, a_member("bob").fediactor
        FediRemoteActor.objects.create(id=KNOWN, username="known", host="peer.example")
        FediFollower.objects.create(actor=alice, remote_actor_id=KNOWN, inbox="https://x/i")
        FediFollowing.objects.create(actor=alice, remote_actor_id=UNREAD)
        FediFollowing.objects.create(actor=alice, remote_actor_id=bob.actor_id)
        out = StringIO()

        with (
            patch("fedi.services.remote_sync.fetch_actor") as fetch,
            patch("fedi.services.remote_sync.actor_defaults") as defaults,
        ):
            fetch.return_value = {"id": UNREAD, "preferredUsername": "unread"}
            defaults.return_value = {"username": "unread", "host": "peer.example"}
            call_command("remember_follow_accounts", stdout=out)

        fetch.assert_called_once_with(UNREAD)
        self.assertEqual(FediRemoteActor.objects.get(id=UNREAD).username, "unread")
        self.assertEqual(json.loads(out.getvalue()), {"remembered": 1, "not_remembered": 0})
