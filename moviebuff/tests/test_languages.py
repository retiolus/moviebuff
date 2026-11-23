from django.test import SimpleTestCase

from moviebuff.languages import language_choices


class LanguageChoicesTests(SimpleTestCase):
    def test_each_language_is_named_in_itself(self):
        names = dict(language_choices())

        self.assertEqual(
            (names["fr"], names["eu"], names["zh"], names["de"]),
            ("Français", "Euskara", "中文", "Deutsch"),
        )
