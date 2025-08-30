from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from fedi.models import FediActor
from fedi.utils_actor import ensure_activitypub_identity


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
