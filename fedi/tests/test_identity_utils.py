from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.exceptions import ImproperlyConfigured
from django.test import TestCase, override_settings

from fedi.models import FediActor
from fedi.utils_actor import canonicalize_local_actor, ensure_activitypub_identity


@override_settings(
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
    ALLOWED_HOSTS=["example.com"],
)
class EnsureIdentityTests(TestCase):
    @override_settings(ACTIVITYPUB_ENABLED=False)
    def test_creates_actor_when_disabled(self):
        User = get_user_model()
        user = User.objects.create_user(username="dave", password="pwd")
        profile = user.userprofile
        profile.fedi_enabled = False
        profile.save()
        # With ActivityPub disabled, no actor is created automatically
        self.assertFalse(FediActor.objects.filter(user=user).exists())

        flags = ensure_activitypub_identity(user)
        self.assertTrue(flags["created_actor"])
        actor = FediActor.objects.get(user=user)
        self.assertEqual(actor.actor_id, "https://example.com/users/dave")
        self.assertFalse(actor.discoverable)
        # Calling again should be idempotent
        flags2 = ensure_activitypub_identity(user)
        self.assertFalse(flags2["created_actor"])

    def test_rotate_keys(self):
        User = get_user_model()
        user = User.objects.create_user(username="erin", password="pwd")
        ensure_activitypub_identity(user, expose=True)
        actor = user.fediactor
        old_pub = actor.public_key_pem
        old_priv = actor.private_key_pem

        flags = ensure_activitypub_identity(user, rotate_keys=True)
        actor.refresh_from_db()
        self.assertTrue(flags["rotated_keys"])
        self.assertNotEqual(actor.public_key_pem, old_pub)
        self.assertNotEqual(actor.private_key_pem, old_priv)


class CanonicalizeActorTests(TestCase):
    @override_settings(
        ACTIVITYPUB_DOMAIN="https://example.com",
        ROOT_URLCONF="moviebuff.urls",
        ALLOWED_HOSTS=["example.com"],
    )
    def test_updates_corrupted_urls(self):
        User = get_user_model()
        user = User.objects.create_user(username="bob", password="pwd")
        ensure_activitypub_identity(user, expose=True)
        actor = user.fediactor
        actor.actor_id = "https://evil.example/users/bob"
        actor.inbox_url = "https://evil.example/inbox/bob"
        actor.outbox_url = "https://evil.example/outbox/bob"
        actor.followers_url = "https://evil.example/followers/bob"
        actor.following_url = "https://evil.example/following/bob"
        actor.save()

        canonicalize_local_actor(actor, save=True)
        actor.refresh_from_db()
        self.assertEqual(actor.actor_id, "https://example.com/users/bob")
        self.assertEqual(actor.inbox_url, "https://example.com/users/bob/inbox")
        self.assertEqual(actor.outbox_url, "https://example.com/users/bob/outbox")
        self.assertEqual(actor.followers_url, "https://example.com/users/bob/followers")
        self.assertEqual(actor.following_url, "https://example.com/users/bob/following")

    @override_settings(
        ACTIVITYPUB_DOMAIN="https://example.com",
        ROOT_URLCONF="moviebuff.urls",
        ALLOWED_HOSTS=["example.com"],
    )
    def test_requires_https_urls(self):
        User = get_user_model()
        user = User.objects.create_user(username="carl", password="pwd")
        ensure_activitypub_identity(user, expose=True)
        actor = user.fediactor

        with patch("fedi.utils_actor.absolute_url", return_value="http://example.com/bad"):
            with self.assertRaises(ImproperlyConfigured):
                canonicalize_local_actor(actor)
