"""The language a note's words are labelled with, as sent and as read."""

from django.test import SimpleTestCase

from fedi.services.languages import labelled, language_of


class LanguageReadTests(SimpleTestCase):
    def test_the_first_label_of_the_first_map_is_the_language(self):
        for obj, read in (
            ({"contentMap": {"fr": "x"}}, "fr"),
            ({"contentMap": {"fr-CA": "x"}}, "fr"),
            ({"contentMap": {"zh_Hant": "x"}}, "zh"),
            ({"contentMap": {"AST": "x"}}, "ast"),
            ({"nameMap": {"de": "x"}}, "de"),
            ({"summaryMap": {"it": "x"}}, "it"),
            ({"contentMap": {"es": "x"}, "nameMap": {"de": "x"}}, "es"),
            ({"contentMap": {}, "nameMap": {"de": "x"}}, "de"),
        ):
            with self.subTest(obj=obj):
                self.assertEqual(language_of(obj), read)

    def test_a_label_naming_no_language_is_none(self):
        for obj in (
            {},
            {"content": "x"},
            {"contentMap": {"und": "x"}},
            {"contentMap": {"français": "x"}},
            {"contentMap": {"x": "x"}},
            {"contentMap": {"1234": "x"}},
            {"contentMap": "fr"},
            {"contentMap": ["fr"]},
            {"@context": [{"@language": "fr"}], "content": "x"},
        ):
            with self.subTest(obj=obj):
                self.assertEqual(language_of(obj), "")


class LanguageSentTests(SimpleTestCase):
    def test_the_words_go_out_under_their_language(self):
        self.assertEqual(labelled("<p>x</p>", "fr"), {"contentMap": {"fr": "<p>x</p>"}})

    def test_words_in_no_language_said_go_out_unlabelled(self):
        self.assertEqual(labelled("<p>x</p>", ""), {})
        self.assertEqual(labelled("", "fr"), {})
