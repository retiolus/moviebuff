"""Every test begins in the site's default language.

A French request leaves French on the thread: the runner resets it before each test.
"""

from django.conf import settings
from django.test import SimpleTestCase
from django.utils import translation


class EveryTestBeginsInTheDefaultLanguageTests(SimpleTestCase):
    def test_1_a_test_leaves_french_behind(self):
        translation.activate("fr")

        self.assertEqual(translation.get_language(), "fr")

    def test_2_the_next_one_does_not_inherit_it(self):
        self.assertEqual(translation.get_language(), settings.LANGUAGE_CODE)
