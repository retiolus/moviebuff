"""The sample environment files can be copied as they are.

django-environ reads everything after ``=`` as the value, a trailing comment
included, so a comment on a value line ends up inside the setting.
"""

import re
from pathlib import Path

from django.test import SimpleTestCase

ENV_DIR = Path(__file__).resolve().parents[2] / "env"

# Whitespace then "#" after the "=": what a reader takes for a comment.
TRAILING_COMMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*\s#")


class EnvSampleTests(SimpleTestCase):
    def test_no_value_line_carries_a_comment(self):
        samples = sorted(ENV_DIR.glob(".env.*"))
        self.assertTrue(samples)

        for sample in samples:
            for number, line in enumerate(sample.read_text(encoding="utf-8").splitlines(), 1):
                with self.subTest(sample=sample.name, line=number):
                    self.assertIsNone(TRAILING_COMMENT.match(line), line)
