import json
from django.test import RequestFactory, TestCase, override_settings
from fedi.views import nodeinfo_wellknown, nodeinfo_2_1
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
