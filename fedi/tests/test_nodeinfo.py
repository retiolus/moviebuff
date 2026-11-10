import json
import re
from unittest.mock import patch

import requests
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import RequestFactory, TestCase, override_settings

from fedi.tests.fakes import ServedBody, resolving_publicly
from fedi.utils import advertises_moviebuff, nodeinfo_of_host
from fedi.views import nodeinfo_2_0, nodeinfo_2_1, nodeinfo_wellknown
from moviebuff.version import Version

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
    def test_wellknown(self):
        rf = RequestFactory()
        request = rf.get("/.well-known/nodeinfo")
        response = nodeinfo_wellknown(request)
        self.assertEqual(response.status_code, 200)
        data = json.loads(response.content)
        self.assertEqual(
            data["links"][0]["href"],
            "http://testserver/nodeinfo/2.1",
        )
        self.assertEqual(
            data["links"][1]["href"],
            "http://testserver/nodeinfo/2.0",
        )

    def test_nodeinfo(self):
        User = get_user_model()
        User.objects.create_user(username="alice")
        rf = RequestFactory()
        request = rf.get("/nodeinfo/2.1")
        response = nodeinfo_2_1(request)
        self.assertEqual(response.status_code, 200)
        data = json.loads(response.content)
        self.assertEqual(data["software"]["name"], "moviebuff")
        self.assertEqual(data["software"]["version"], "1.0.0+2.4802b251")
        self.assertEqual(data["protocols"], ["activitypub", "neodb"])
        self.assertEqual(data["usage"]["users"]["total"], 1)

    def test_advertises_neodb_alongside_activitypub(self):
        """NeoDB reads the protocols list to recognise a catalogue sibling."""
        rf = RequestFactory()
        for version, view in (("2.1", nodeinfo_2_1), ("2.0", nodeinfo_2_0)):
            with self.subTest(version=version):
                data = json.loads(view(rf.get(f"/nodeinfo/{version}")).content)
                self.assertEqual(data["protocols"], ["activitypub", "neodb"])

    def test_node_environment_follows_the_deployment(self):
        """nodeEnvironment is driven by DJANGO_ENV, never an operator string."""
        rf = RequestFactory()
        for env_name in ("production", "development"):
            with self.subTest(env=env_name), override_settings(DJANGO_ENV=env_name):
                data = json.loads(nodeinfo_2_1(rf.get("/nodeinfo/2.1")).content)
                self.assertEqual(data["metadata"]["nodeEnvironment"], env_name)

    def test_software_name_matches_schema_pattern(self):
        """A name outside ^[a-z0-9-]+$ makes validating crawlers drop the node."""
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
        """2.0 sets additionalProperties=false; repository/homepage are 2.1 only."""
        rf = RequestFactory()
        data = json.loads(nodeinfo_2_0(rf.get("/nodeinfo/2.0")).content)
        self.assertEqual(set(data["software"]), {"name", "version"})

    def test_2_1_advertises_repository_and_homepage(self):
        rf = RequestFactory()
        data = json.loads(nodeinfo_2_1(rf.get("/nodeinfo/2.1")).content)
        self.assertTrue(data["software"]["repository"].startswith("https://"))
        self.assertTrue(data["software"]["homepage"].startswith("https://"))

    def test_readable_cross_origin(self):
        """Crawlers such as FediDB fetch NodeInfo from a browser."""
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
        # Both hops are dialled at checked addresses now, and a name that
        # resolves to nothing is not asked at all.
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
        """Peers on either side of the lowercasing must still recognise us."""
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
