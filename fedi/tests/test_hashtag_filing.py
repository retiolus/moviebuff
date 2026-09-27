"""What a note is filed under: the hashtags it declares, spelled one way.

Only the ``tag`` array counts — a ``#word`` in the text that nothing declares is
filed nowhere, here as on Mastodon.
"""

from django.test import SimpleTestCase

from fedi.hashtags import HASHTAGS_MAX, filed_under, hashtag_key


def hashtag(name):
    return {"type": "Hashtag", "name": f"#{name}", "href": f"https://x.example/tags/{name}"}


def gladiator():
    return {"type": "Movie", "name": "Gladiator (2000)", "href": "https://example.com/movies/1"}


class FiledUnderTests(SimpleTestCase):
    def test_a_note_is_filed_under_the_words_it_declares(self):
        note = {"tag": [gladiator(), hashtag("Movie"), hashtag("Watched")]}

        self.assertEqual(filed_under(note), " movie watched ")

    def test_a_word_in_the_text_alone_files_nothing(self):
        self.assertEqual(filed_under({"content": "#Movie", "tag": [gladiator()]}), "")

    def test_one_word_spelled_two_ways_is_filed_once(self):
        note = {"tag": [hashtag("Movie"), hashtag("movie"), hashtag("ｍｏｖｉｅ")]}

        self.assertEqual(filed_under(note), " movie ")

    def test_a_single_tag_not_wrapped_in_a_list_still_counts(self):
        self.assertEqual(filed_under({"tag": hashtag("TV")}), " tv ")

    def test_a_note_stuffed_with_words_keeps_the_first_that_fit(self):
        note = {"tag": [hashtag(f"word{i:03}") for i in range(200)]}

        filed = filed_under(note)

        self.assertLessEqual(len(filed), HASHTAGS_MAX)
        self.assertTrue(filed.startswith(" word000 word001 "))

    def test_the_key_drops_the_hash_and_the_case(self):
        self.assertEqual(hashtag_key("#Watched"), "watched")
