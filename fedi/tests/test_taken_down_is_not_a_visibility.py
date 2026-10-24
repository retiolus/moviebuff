"""Migration fedi.0058 gives a post taken down before visibilities the one it had."""

import importlib

from django.apps import apps
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from fedi.models import FediActivity

say_who_it_was_for = importlib.import_module(
    "fedi.migrations.0058_taken_down_is_not_a_visibility"
).say_who_it_was_for


class TakenDownIsNotAVisibilityTests(TestCase):
    def test_a_post_taken_down_back_then_was_public(self):
        actor = get_user_model().objects.create_user(username="alice", password="pwd").fediactor
        gone = FediActivity.objects.create(
            actor=actor,
            ap_id="https://example.com/activities/1",
            type="Delete",
            payload={"type": "Delete"},
            visibility="deleted",
            deleted_at=timezone.now(),
        )

        say_who_it_was_for(apps, None)

        gone.refresh_from_db()
        self.assertEqual(gone.visibility, "public")
