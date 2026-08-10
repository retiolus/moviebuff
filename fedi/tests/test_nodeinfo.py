import json
from unittest.mock import patch

import requests
from django.core.cache import cache
from django.test import RequestFactory, TestCase, override_settings
from fedi.views import nodeinfo_wellknown, nodeinfo_2_1
from fedi.utils import is_moviebuff_host
from django.contrib.auth import get_user_model

@override_settings(ACTIVITYPUB_ENABLED=True, ROOT_URLCONF="moviebuff.urls", MOVIEBUFF_VERSION="1.0.0")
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

    def test_nodeinfo(self):
        User = get_user_model()
        User.objects.create_user(username="alice")
        rf = RequestFactory()
        request = rf.get("/nodeinfo/2.1")
        response = nodeinfo_2_1(request)
        self.assertEqual(response.status_code, 200)
        data = json.loads(response.content)
        self.assertEqual(data["software"]["name"], "MovieBuff")
        self.assertEqual(data["software"]["version"], "1.0.0")
        self.assertEqual(data["protocols"], ["activitypub"])
        self.assertEqual(data["usage"]["users"]["total"], 1)


class MovieBuffHostTests(TestCase):
    def setUp(self):
        cache.clear()

    def _resp(self, data, status=200):
        class _Resp:
            def __init__(self, data, status):
                self.status_code = status
                self._data = data

            def json(self):
                return self._data

            def raise_for_status(self):
                if self.status_code >= 400:
                    raise requests.HTTPError(response=self)

        return _Resp(data, status)

    @patch("fedi.utils.requests.get")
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
        self.assertTrue(is_moviebuff_host("remote"))
        mock_get.side_effect = RuntimeError("should not be called")
        self.assertTrue(is_moviebuff_host("remote"))

    @patch("fedi.utils.requests.get")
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
        self.assertFalse(is_moviebuff_host("remote"))
        mock_get.side_effect = RuntimeError("should not be called")
        self.assertFalse(is_moviebuff_host("remote"))

    @patch("fedi.utils.requests.get", side_effect=requests.RequestException)
    def test_returns_false_on_error(self, mock_get):
        self.assertFalse(is_moviebuff_host("remote"))
