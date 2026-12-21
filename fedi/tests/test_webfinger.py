from xml.etree import ElementTree

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

XRD = "http://docs.oasis-open.org/ns/xri/xrd-1.0"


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

    def test_webfinger_finds_a_member_kept_out_of_search_but_not_one_off_the_fediverse(self):
        User = get_user_model()
        for username, enabled, found in (("bob", True, 200), ("eve", False, 404)):
            with self.subTest(username=username):
                profile = User.objects.create_user(username=username, password="pwd").userprofile
                profile.fedi_enabled = enabled
                profile.fedi_discoverable = False
                profile.save()

                response = self.client.get(
                    "/.well-known/webfinger", {"resource": f"acct:{username}@example.com"}
                )
                self.assertEqual(response.status_code, found)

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
                links = {link["rel"]: link.get("href") for link in data["links"]}
                self.assertEqual(links["self"], actor)
                self.assertEqual(links["http://webfinger.net/rel/profile-page"], profile)
                self.assertNotIn("https://www.w3.org/ns/activitystreams#Service", links)

    def test_webfinger_names_the_server_s_own_actor_by_its_name_its_address_or_the_server_s(self):
        actor = "https://example.com/actor"
        for resource, subject in (
            ("acct:EXAMPLE.com@Example.COM", "acct:example.com@example.com"),
            ("https://example.com/actor", actor),
            ("https://example.com/", actor),
            ("https://Example.COM", actor),
        ):
            with self.subTest(resource=resource):
                response = self.client.get("/.well-known/webfinger", {"resource": resource})

                data = response.json()
                self.assertEqual(data["subject"], subject)
                links = {link["rel"]: link["href"] for link in data["links"]}
                self.assertEqual(
                    links,
                    {"self": actor, "https://www.w3.org/ns/activitystreams#Service": actor},
                )
        for resource in (
            "https://example.com/?page=1",
            "https://example.com/#top",
            "https://example.com/;x",
            "http://example.com/",
            "https://other.example/",
        ):
            with self.subTest(resource=resource):
                response = self.client.get("/.well-known/webfinger", {"resource": resource})

                self.assertEqual(response.status_code, 404)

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


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class HostMetaTests(TestCase):
    TEMPLATE = "https://example.com/.well-known/webfinger?resource={uri}"

    def test_host_meta_points_at_webfinger_in_xrd(self):
        response = self.client.get("/.well-known/host-meta", HTTP_ORIGIN="https://elk.zone")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/xrd+xml; charset=utf-8")
        self.assertEqual(response["Cache-Control"], "public, max-age=60, stale-while-revalidate=60")
        self.assertEqual(response["Access-Control-Allow-Origin"], "*")
        self.assertIn("Accept", response["Vary"].split(", "))
        link = ElementTree.fromstring(response.content).find(f"{{{XRD}}}Link")
        self.assertEqual(link.attrib, {"rel": "lrdd", "template": self.TEMPLATE})

    def test_host_meta_stays_xrd_unless_json_is_preferred(self):
        for accept in ("*/*", "text/html,*/*;q=0.8", "application/xrd+xml, application/json;q=0.1"):
            with self.subTest(accept=accept):
                response = self.client.get("/.well-known/host-meta", HTTP_ACCEPT=accept)

                self.assertEqual(response["Content-Type"], "application/xrd+xml; charset=utf-8")

    def test_host_meta_answers_in_json_where_asked(self):
        for path, accept in (
            ("/.well-known/host-meta.json", "*/*"),
            ("/.well-known/host-meta", "application/json"),
            ("/.well-known/host-meta", "application/jrd+json"),
        ):
            with self.subTest(path=path, accept=accept):
                response = self.client.get(path, HTTP_ACCEPT=accept)

                self.assertEqual(response["Content-Type"], "application/json")
                self.assertEqual(
                    response.json(), {"links": [{"rel": "lrdd", "template": self.TEMPLATE}]}
                )

    def test_host_meta_answers_a_preflight(self):
        response = self.client.options("/.well-known/host-meta")

        self.assertEqual(response.status_code, 204)
        self.assertEqual(response["Access-Control-Allow-Origin"], "*")

    @override_settings(ACTIVITYPUB_ENABLED=False)
    def test_host_meta_is_absent_without_federation(self):
        self.assertEqual(self.client.get("/.well-known/host-meta").status_code, 404)
