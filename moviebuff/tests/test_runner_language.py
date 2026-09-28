"""Every test begins in the site's default language.

A request in French activates French for the thread and nothing puts it back,
so a test drawing something without a request of its own read it in whatever
language the test before it left. The runner resets it before each test.

The two tests below run in the order unittest sorts them: the first leaves
French behind on purpose, the second is what it would have been left to.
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
