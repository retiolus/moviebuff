from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class WebfingerTests(TestCase):
    def test_webfinger_success(self):
        User = get_user_model()
        user = User.objects.create_user(username="alice", password="pwd")
        profile = user.userprofile
        profile.fedi_enabled = True
        profile.save()

        response = self.client.get(
            "/.well-known/webfinger",
            {"resource": "acct:alice@example.com"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/jrd+json")
        self.assertEqual(response["Cache-Control"], "public, max-age=60, stale-while-revalidate=60")
        data = response.json()
        self.assertEqual(data["subject"], "acct:alice@example.com")
        self.assertEqual(
            data["aliases"],
            [
                "https://example.com/user/alice/",
                "https://example.com/users/alice",
            ],
        )
        links = {link["rel"]: link for link in data["links"]}
        self.assertEqual(
            links["self"]["href"],
            "https://example.com/users/alice",
        )
        self.assertEqual(
            links["http://webfinger.net/rel/profile-page"]["href"],
            "https://example.com/user/alice/",
        )

    def test_webfinger_includes_avatar(self):
        User = get_user_model()
        user = User.objects.create_user(username="alice", password="pwd")
        profile = user.userprofile
        profile.fedi_enabled = True
        profile.avatar_url = "https://example.com/avatar.jpg"
        profile.save()

        response = self.client.get(
            "/.well-known/webfinger",
            {"resource": "acct:alice@example.com"},
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        links = {link["rel"]: link for link in data["links"]}
        self.assertEqual(
            links["http://webfinger.net/rel/avatar"]["href"],
            profile.avatar_url,
        )

    def test_webfinger_success_by_url(self):
        User = get_user_model()
        user = User.objects.create_user(username="alice", password="pwd")
        profile = user.userprofile
        profile.fedi_enabled = True
        profile.save()

        response = self.client.get(
            "/.well-known/webfinger",
            {"resource": "https://example.com/users/alice"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/jrd+json")
        data = response.json()
        self.assertEqual(data["subject"], "https://example.com/users/alice")
        self.assertCountEqual(
            data["aliases"],
            [
                "https://example.com/user/alice/",
                "acct:alice@example.com",
            ],
        )
        links = {link["rel"]: link for link in data["links"]}
        self.assertEqual(
            links["self"]["href"],
            "https://example.com/users/alice",
        )
        self.assertEqual(
            links["http://webfinger.net/rel/profile-page"]["href"],
            "https://example.com/user/alice/",
        )

    def test_webfinger_not_found_for_non_discoverable(self):
        User = get_user_model()
        user = User.objects.create_user(username="bob", password="pwd")
        profile = user.userprofile
        profile.fedi_enabled = True
        profile.fedi_discoverable = False
        profile.save()

        response = self.client.get(
            "/.well-known/webfinger",
            {"resource": "acct:bob@example.com"},
        )
        self.assertEqual(response.status_code, 404)
