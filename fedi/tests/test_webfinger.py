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

    def test_webfinger_answers_any_case_in_the_members_own_spelling(self):
        get_user_model().objects.create_user(username="TheLazyMovieGoer", password="pwd")

        actor = "https://example.com/users/TheLazyMovieGoer"
        acct = "acct:TheLazyMovieGoer@example.com"
        profile = "https://example.com/user/TheLazyMovieGoer/"
        for resource, subject, alias in (
            ("acct:thelazymoviegoer@EXAMPLE.com", acct, actor),
            ("https://Example.com/users/THELAZYMOVIEGOER", actor, acct),
            ("https://example.com/user/thelazymoviegoer/", actor, acct),
        ):
            with self.subTest(resource=resource):
                response = self.client.get("/.well-known/webfinger", {"resource": resource})
                self.assertEqual(response.status_code, 200)
                data = response.json()
                self.assertEqual(data["subject"], subject)
                self.assertEqual(data["aliases"], [profile, alias])
                links = {link["rel"]: link["href"] for link in data["links"]}
                self.assertEqual(links["self"], actor)
                self.assertEqual(links["http://webfinger.net/rel/profile-page"], profile)

    def test_webfinger_names_the_server_s_own_actor_whatever_the_case_asked(self):
        response = self.client.get(
            "/.well-known/webfinger", {"resource": "acct:EXAMPLE.com@Example.COM"}
        )

        self.assertEqual(response.json()["subject"], "acct:example.com@example.com")

    def test_webfinger_prefers_the_exact_name_and_refuses_a_guess_between_two(self):
        User = get_user_model()
        for name in ("bob", "Bob", "BOB"):
            User.objects.create_user(username=name, password="pwd")

        exact = self.client.get("/.well-known/webfinger", {"resource": "acct:BOB@example.com"})
        guess = self.client.get("/.well-known/webfinger", {"resource": "acct:bOb@example.com"})

        self.assertEqual(exact.json()["subject"], "acct:BOB@example.com")
        self.assertEqual(guess.status_code, 404)

    def test_webfinger_is_readable_from_any_page_found_or_not(self):
        get_user_model().objects.create_user(username="alice", password="pwd")

        for resource, status in (("acct:alice@example.com", 200), ("acct:nobody@example.com", 404)):
            with self.subTest(resource=resource):
                response = self.client.get(
                    "/.well-known/webfinger",
                    {"resource": resource},
                    HTTP_ORIGIN="https://elk.zone",
                )
                self.assertEqual(response.status_code, status)
                self.assertEqual(response["Access-Control-Allow-Origin"], "*")
        preflight = self.client.options("/.well-known/webfinger")
        self.assertEqual(preflight.status_code, 204)
        self.assertIn("GET", preflight["Access-Control-Allow-Methods"])
