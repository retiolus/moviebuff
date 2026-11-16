import json

from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, override_settings

from fedi.log import FediJsonFormatter
from moviebuff.logs import log_evt
from moviebuff.middleware import RequestLoggingMiddleware


class LoggingUtilsTests(SimpleTestCase):
    def test_redaction(self):
        with self.assertLogs("fedi", level="INFO") as cm:
            log_evt("test.redact", signature="abc", Authorization="secret")
        formatter = FediJsonFormatter()
        data = json.loads(formatter.format(cm.records[0]))
        self.assertEqual(data["signature"], "[REDACTED]")
        self.assertEqual(data["Authorization"], "[REDACTED]")

    @override_settings(LOG_REQUESTS=True)
    def test_request_log_records_method_and_path_only(self):
        request = RequestFactory().post("/accounts/register/?invite=abc", {"field": "typed-value"})
        with self.assertLogs("fedi", level="INFO") as cm:
            RequestLoggingMiddleware(lambda request: HttpResponse())(request)
        line = FediJsonFormatter().format(cm.records[0])
        data = json.loads(line)
        self.assertEqual(set(data), {"ts", "level", "evt", "method", "path"})
        self.assertEqual(data["method"], "POST")
        self.assertEqual(data["path"], "/accounts/register/")
        self.assertNotIn("typed-value", line)
