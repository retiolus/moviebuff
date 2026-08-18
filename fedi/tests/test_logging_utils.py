import json
import os

from django.test import SimpleTestCase

from fedi.log import FediJsonFormatter
from moviebuff.logs import log_evt


class LoggingUtilsTests(SimpleTestCase):
    def test_redaction(self):
        with self.assertLogs("fedi", level="INFO") as cm:
            log_evt("test.redact", signature="abc", Authorization="secret")
        formatter = FediJsonFormatter()
        data = json.loads(formatter.format(cm.records[0]))
        self.assertEqual(data["signature"], "[REDACTED]")
        self.assertEqual(data["Authorization"], "[REDACTED]")

    def test_body_debug(self):
        os.environ["AP_DEBUG_BODIES"] = "true"
        try:
            with self.assertLogs("fedi", level="INFO") as cm:
                log_evt("test.body", body=b"hello world")
        finally:
            os.environ.pop("AP_DEBUG_BODIES", None)
        formatter = FediJsonFormatter()
        data = json.loads(formatter.format(cm.records[0]))
        self.assertIn("body_preview", data)
        self.assertEqual(data["body_size"], 11)
        self.assertIn("body_sha256", data)
