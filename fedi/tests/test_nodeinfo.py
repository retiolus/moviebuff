import json
import re
from datetime import timedelta
from importlib import import_module
from unittest.mock import patch

import requests
from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection
from django.test import RequestFactory, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from fedi.models import FediActivity
from fedi.tests.fakes import ServedBody, resolving_publicly
from fedi.utils import advertises_moviebuff, nodeinfo_of_host
from fedi.views import nodeinfo_2_0, nodeinfo_2_1, nodeinfo_wellknown
from moviebuff.version import Version
from users.models import Restriction

seen_when_last_signed_in = import_module(
    "users.migrations.0029_profile_last_seen_on"
).seen_when_last_signed_in

# The NodeInfo schema constrains software.name to this pattern.
SOFTWARE_NAME_PATTERN = re.compile(r"^[a-z0-9-]+$")

# Every key the schema marks as required at the root of a NodeInfo document.
REQUIRED_KEYS = {
    "version",
    "software",
    "protocols",
    "services",
    "openRegistrations",
    "usage",
    "metadata",
}


@override_settings(ACTIVITYPUB_ENABLED=True, ROOT_URLCONF="moviebuff.urls")
@patch("fedi.views.running_version", lambda: Version(release="1.0.0", commits=2, commit="4802b251"))
class NodeInfoTests(TestCase):
    @override_settings(ACTIVITYPUB_DOMAIN="https://example.com")
    def test_wellknown(self):
        rf = RequestFactory()
        request = rf.get("/.well-known/nodeinfo")
        response = nodeinfo_wellknown(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Cache-Control"], "public, max-age=60, stale-while-revalidate=60")
        data = json.loads(response.content)
        self.assertEqual(
            data["links"],
            [
                {
                    "rel": "http://nodeinfo.diaspora.software/ns/schema/2.1",
                    "href": "http://testserver/nodeinfo/2.1",
                },
                {
                    "rel": "http://nodeinfo.diaspora.software/ns/schema/2.0",
                    "href": "http://testserver/nodeinfo/2.0",
                },
                {
                    "rel": "https://www.w3.org/ns/activitystreams#Application",
                    "href": "https://example.com/actor",
                },
            ],
        )

    def test_nodeinfo(self):
        User = get_user_model()
        User.objects.create_user(username="alice")
        rf = RequestFactory()
        request = rf.get("/nodeinfo/2.1")
        response = nodeinfo_2_1(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Cache-Control"], "public, max-age=60, stale-while-revalidate=60")
        data = json.loads(response.content)
        self.assertEqual(data["software"]["name"], "moviebuff")
        self.assertEqual(data["software"]["version"], "1.0.0+2.4802b251")
        self.assertEqual(data["protocols"], ["activitypub", "neodb"])
        self.assertEqual(data["usage"]["users"]["total"], 1)

    def test_usage_counts_members_who_used_the_site_lately_and_their_posts(self):
        User = get_user_model()
        now = timezone.now()

        def member(name, *, signed_in_days_ago=None, restriction="", active=True):
            user = User.objects.create_user(username=name, is_active=active)
            if signed_in_days_ago is not None:
                user.last_login = now - timedelta(days=signed_in_days_ago)
                user.save(update_fields=["last_login"])
            if restriction:
                user.userprofile.restriction = restriction
                user.userprofile.save(update_fields=["restriction"])
            return user

        def posts(user, n, *, kind="Create", visibility="public"):
            for i in range(n):
                FediActivity.objects.create(
                    actor=user.fediactor,
                    ap_id=f"https://example.com/activities/{user.username}-{kind}-{visibility}-{i}",
                    type=kind,
                    payload={"type": kind, "object": {"type": "Note"}},
                    visibility=visibility,
                )

        today = member("today", signed_in_days_ago=1)
        posts(today, 1)
        # An edited post is rewritten in place as its Update; one kept to its author is no post.
        posts(today, 1, kind="Update")
        posts(today, 2, visibility="direct")
        member("last_season", signed_in_days_ago=90)
        posts(member("long_ago", signed_in_days_ago=400), 1)
        member("never")
        posts(member("suspended", signed_in_days_ago=1, restriction=Restriction.SUSPENDED), 3)
        member("leaving", signed_in_days_ago=1, restriction=Restriction.LEAVING)
        member("limited", signed_in_days_ago=1, restriction=Restriction.LIMITED)
        member("inactive", signed_in_days_ago=1, active=False)
        # Seen since the column was added from the day each last signed in.
        seen_when_last_signed_in(apps, None)
        reader = member("reader", signed_in_days_ago=400)
        reader.userprofile.last_seen_on = timezone.localdate(now - timedelta(days=2))
        reader.userprofile.save(update_fields=["last_seen_on"])
        rf = RequestFactory()

        for version, view in (("2.1", nodeinfo_2_1), ("2.0", nodeinfo_2_0)):
            with self.subTest(version=version):
                usage = json.loads(view(rf.get(f"/nodeinfo/{version}")).content)["usage"]

                self.assertEqual(
                    usage["users"], {"total": 6, "activeMonth": 3, "activeHalfyear": 4}
                )
                self.assertEqual(usage["localPosts"], 3)

    def test_a_members_day_on_the_site_is_noted_once_a_day(self):
        user = get_user_model().objects.create_user(username="ada")
        profile = user.userprofile

        def visit(page="/about/"):
            with CaptureQueriesContext(connection) as queries:
                self.client.get(page)
            profile.refresh_from_db()
            return [q["sql"] for q in queries if q["sql"].startswith("UPDATE")]

        self.assertEqual((visit(), profile.last_seen_on), ([], None))
        self.client.force_login(user)
        self.assertEqual((len(visit()), profile.last_seen_on), (1, timezone.localdate()))
        self.assertEqual(visit(), [])
        profile.last_seen_on = timezone.localdate() - timedelta(days=1)
        profile.save(update_fields=["last_seen_on"])
        # A tab left in the background asking for news is nobody there.
        self.assertEqual(visit(reverse("notification_count") + "?away=1"), [])
        self.assertEqual((len(visit()), profile.last_seen_on), (1, timezone.localdate()))

    def test_advertises_neodb_alongside_activitypub(self):
        rf = RequestFactory()
        for version, view in (("2.1", nodeinfo_2_1), ("2.0", nodeinfo_2_0)):
            with self.subTest(version=version):
                data = json.loads(view(rf.get(f"/nodeinfo/{version}")).content)
                self.assertEqual(data["protocols"], ["activitypub", "neodb"])

    def test_node_environment_follows_the_deployment(self):
        rf = RequestFactory()
        for env_name in ("production", "development"):
            with self.subTest(env=env_name), override_settings(DJANGO_ENV=env_name):
                data = json.loads(nodeinfo_2_1(rf.get("/nodeinfo/2.1")).content)
                self.assertEqual(data["metadata"]["nodeEnvironment"], env_name)

    def test_software_name_matches_schema_pattern(self):
        rf = RequestFactory()
        for version, view in (("2.1", nodeinfo_2_1), ("2.0", nodeinfo_2_0)):
            with self.subTest(version=version):
                data = json.loads(view(rf.get(f"/nodeinfo/{version}")).content)
                self.assertRegex(data["software"]["name"], SOFTWARE_NAME_PATTERN)

    def test_documents_carry_every_required_key(self):
        rf = RequestFactory()
        for version, view in (("2.1", nodeinfo_2_1), ("2.0", nodeinfo_2_0)):
            with self.subTest(version=version):
                data = json.loads(view(rf.get(f"/nodeinfo/{version}")).content)
                self.assertEqual(REQUIRED_KEYS - set(data), set())
                self.assertEqual(data["version"], version)

    def test_2_0_omits_keys_its_schema_forbids(self):
        rf = RequestFactory()
        data = json.loads(nodeinfo_2_0(rf.get("/nodeinfo/2.0")).content)
        self.assertEqual(set(data["software"]), {"name", "version"})

    def test_2_1_advertises_repository_and_homepage(self):
        rf = RequestFactory()
        data = json.loads(nodeinfo_2_1(rf.get("/nodeinfo/2.1")).content)
        self.assertTrue(data["software"]["repository"].startswith("https://"))
        self.assertTrue(data["software"]["homepage"].startswith("https://"))

    @override_settings(SOURCE_URL="https://git.example.com/me/moviebuff")
    def test_2_1_names_the_code_this_server_says_it_runs(self):
        data = json.loads(nodeinfo_2_1(RequestFactory().get("/nodeinfo/2.1")).content)

        self.assertEqual(data["software"]["repository"], "https://git.example.com/me/moviebuff")

    def test_readable_cross_origin(self):
        rf = RequestFactory()
        for path, view in (
            ("/.well-known/nodeinfo", nodeinfo_wellknown),
            ("/nodeinfo/2.1", nodeinfo_2_1),
            ("/nodeinfo/2.0", nodeinfo_2_0),
        ):
            with self.subTest(path=path):
                response = view(rf.get(path, HTTP_ORIGIN="https://fedidb.org"))
                self.assertEqual(response["Access-Control-Allow-Origin"], "*")

    def test_preflight_is_answered(self):
        rf = RequestFactory()
        response = nodeinfo_2_1(rf.options("/nodeinfo/2.1"))
        self.assertEqual(response.status_code, 204)
        self.assertEqual(response["Access-Control-Allow-Origin"], "*")
        self.assertIn("GET", response["Access-Control-Allow-Methods"])

    def test_content_type_names_the_schema(self):
        rf = RequestFactory()
        for version, view in (("2.1", nodeinfo_2_1), ("2.0", nodeinfo_2_0)):
            with self.subTest(version=version):
                response = view(rf.get(f"/nodeinfo/{version}"))
                self.assertEqual(
                    response["Content-Type"],
                    "application/json; profile="
                    f'"http://nodeinfo.diaspora.software/ns/schema/{version}#"',
                )

    def test_metadata_names_the_instance(self):
        rf = RequestFactory()
        data = json.loads(nodeinfo_2_1(rf.get("/nodeinfo/2.1")).content)
        self.assertTrue(data["metadata"]["nodeName"])
        self.assertTrue(data["metadata"]["nodeDescription"])

    def test_open_registrations_follows_the_setting(self):
        rf = RequestFactory()
        for mode, said in (("open", True), ("approval", True), ("closed", False)):
            with self.subTest(mode=mode), override_settings(REGISTRATION_MODE=mode):
                data = json.loads(nodeinfo_2_1(rf.get("/nodeinfo/2.1")).content)
                self.assertIs(data["openRegistrations"], said)


class MovieBuffHostTests(TestCase):
    def setUp(self):
        cache.clear()
        resolver = resolving_publicly()
        resolver.start()
        self.addCleanup(resolver.stop)

    def _resp(self, data, status=200):
        class _Resp:
            def __init__(self, data, status):
                self.status_code = status
                self.raw = ServedBody(json.dumps(data).encode())

            def close(self):
                pass

            def raise_for_status(self):
                if self.status_code >= 400:
                    raise requests.HTTPError(response=self)

        return _Resp(data, status)

    @patch("fedi.utils.dialling.get")
    def test_detects_moviebuff(self, mock_get):
        mock_get.side_effect = [
            self._resp(
                {
                    "links": [
                        {
                            "rel": "http://nodeinfo.diaspora.software/ns/schema/2.1",
                            "href": "https://remote/nodeinfo/2.1",
                        }
                    ]
                }
            ),
            self._resp({"software": {"name": "MovieBuff"}}),
        ]
        self.assertTrue(advertises_moviebuff(nodeinfo_of_host("remote")))
        mock_get.side_effect = RuntimeError("should not be called")
        self.assertTrue(advertises_moviebuff(nodeinfo_of_host("remote")))

    @patch("fedi.utils.dialling.get")
    def test_detects_moviebuff_whatever_the_casing(self, mock_get):
        for name in ("moviebuff", "MovieBuff"):
            with self.subTest(name=name):
                cache.clear()
                mock_get.side_effect = [
                    self._resp(
                        {
                            "links": [
                                {
                                    "rel": "http://nodeinfo.diaspora.software/ns/schema/2.1",
                                    "href": "https://remote/nodeinfo/2.1",
                                }
                            ]
                        }
                    ),
                    self._resp({"software": {"name": name}}),
                ]
                self.assertTrue(advertises_moviebuff(nodeinfo_of_host("remote")))

    @patch("fedi.utils.dialling.get")
    def test_returns_false_for_other_software(self, mock_get):
        mock_get.side_effect = [
            self._resp(
                {
                    "links": [
                        {
                            "rel": "http://nodeinfo.diaspora.software/ns/schema/2.1",
                            "href": "https://remote/nodeinfo/2.1",
                        }
                    ]
                }
            ),
            self._resp({"software": {"name": "Mastodon"}}),
        ]
        self.assertFalse(advertises_moviebuff(nodeinfo_of_host("remote")))
        mock_get.side_effect = RuntimeError("should not be called")
        self.assertFalse(advertises_moviebuff(nodeinfo_of_host("remote")))

    @patch("fedi.utils.dialling.get", side_effect=requests.RequestException)
    def test_returns_false_on_error(self, mock_get):
        self.assertFalse(advertises_moviebuff(nodeinfo_of_host("remote")))
