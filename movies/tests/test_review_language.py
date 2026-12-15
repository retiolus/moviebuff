"""The language a film review is written in: chosen here, said on the wire."""

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.test import TestCase, override_settings
from django.urls import reverse

from moviebuff.reviews import writing_language
from movies.models import Watched
from movies.tests.test_logging import complete_movie
from tv.models import TvShow, TvWatch
from users.models import UserProfile

SELECTED = '<option value="{}" selected>'


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class ReviewLanguageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("alice", password="pwd")
        cls.movie = complete_movie()

    def setUp(self):
        self.client.force_login(self.user)

    def log(self, typed="2026-08-13", **fields):
        self.client.post(
            reverse("add_to_watched", args=[self.movie.id]),
            {"watched_date": typed, "rating": "4.0", **fields},
        )
        return Watched.objects.filter(user=self.user, movie=self.movie).latest("pk")

    def note(self, entry):
        entry.refresh_from_db()
        return entry.activity.payload["object"]

    def test_a_review_carries_its_language_beside_the_same_text(self):
        note = self.note(self.log(review="Un grand film.", language="fr"))

        self.assertEqual(note["contentMap"], {"fr": note["content"]})

    def test_the_sentence_follows_a_language_this_server_is_translated_into(self):
        note = self.note(self.log("March 2015", review="Un grand film.", language="fr"))

        self.assertTrue(note["content"].startswith("<p>Vu <a"), note["content"])
        self.assertIn("</a> en mars 2015.", note["content"])
        self.assertIn("Noté 4.0/5", note["content"])

    def test_sentence_review_and_hashtags_are_paragraphs_of_their_own(self):
        note = self.note(self.log(review="A great movie.", language="en"))

        self.assertIn("Rated 4.0/5 ⭐️⭐️⭐️⭐️</p><p>A great movie.</p><p>", note["content"])
        self.assertTrue(note["content"].endswith("#Rated</a></p>"), note["content"])
        self.assertNotIn("</p><br>", note["content"])

    def test_the_sentence_stays_english_beside_a_language_it_is_not_translated_into(self):
        note = self.note(self.log(review="Una gran película.", language="es"))

        self.assertEqual(list(note["contentMap"]), ["es"])
        self.assertTrue(note["content"].startswith("<p>Watched <a"), note["content"])

    def test_a_spoiler_warning_is_in_the_reviews_language(self):
        note = self.note(self.log(review="Il était mort.", language="fr", spoiler="on"))

        self.assertTrue(note["summary"].startswith("Spoiler : "), note["summary"])

    def test_without_words_there_is_no_language_and_the_sentence_is_english(self):
        entry = self.log(review="", language="fr")
        note = self.note(entry)

        self.assertEqual(entry.language, "")
        self.assertNotIn("contentMap", note)
        self.assertTrue(note["content"].startswith("<p>Watched <a"), note["content"])

    def test_a_review_in_no_language_said_carries_none(self):
        note = self.note(self.log(review="Un grand film.", language=""))

        self.assertNotIn("contentMap", note)
        self.assertTrue(note["content"].startswith("<p>Watched <a"), note["content"])

    def test_taking_the_words_out_takes_the_language_with_them(self):
        entry = self.log(review="Un grand film.", language="fr")

        self.client.post(
            reverse("edit_watched", args=[entry.id]),
            {"watched_date": "2026-08-13", "rating": "4.0", "review": "", "language": "fr"},
        )

        self.assertEqual(Watched.objects.get(pk=entry.pk).language, "")
        self.assertNotIn("contentMap", self.note(entry))

    def test_naming_the_language_of_words_already_out_publishes_it(self):
        entry = self.log(review="Un grand film.", language="")

        self.client.post(
            reverse("edit_watched", args=[entry.id]),
            {
                "watched_date": "2026-08-13",
                "rating": "4.0",
                "review": "Un grand film.",
                "language": "fr",
            },
        )

        note = self.note(entry)
        self.assertEqual(entry.activity.type, "Update")
        self.assertEqual(note["contentMap"], {"fr": note["content"]})
        self.assertTrue(note["content"].startswith("<p>Vu <a"), note["content"])

    def test_a_rough_date_says_how_rough_it_is_in_a_field_of_its_own(self):
        for typed, precision in (("2015", "year"), ("March 2015", "month")):
            with self.subTest(typed=typed):
                note = self.note(self.log(typed, review="Bien.", language="fr"))
                self.assertEqual(note["startTimePrecision"], precision)

        self.assertNotIn("startTimePrecision", self.note(self.log("2026-08-13")))

    def test_a_new_review_is_offered_in_the_language_of_the_last_one(self):
        self.log(review="Muy buena.", language="es")

        page = self.client.get(reverse("add_to_watched", args=[self.movie.id]))

        self.assertContains(page, SELECTED.format("es"))

    def test_a_review_from_before_rows_were_dated_does_not_decide_the_language(self):
        old = self.log(review="Alte Worte.", language="de")
        Watched.objects.filter(pk=old.pk).update(created_at=None)
        TvWatch.objects.create(
            user=self.user,
            show=TvShow.objects.create(tmdb_id=1396, title="Breaking Bad"),
            review="Parole nuove.",
            language="it",
            watched_precision="unknown",
        )

        self.assertEqual(writing_language(self.user), "it")

    def test_the_language_is_looked_up_once_per_user_object(self):
        with self.assertNumQueries(3):
            writing_language(self.user)
            writing_language(self.user)

    def test_a_visitor_is_offered_no_language(self):
        self.assertEqual(writing_language(None), "")
        self.assertEqual(writing_language(AnonymousUser()), "")

    def test_a_first_review_is_offered_in_the_language_the_page_is_read_in(self):
        page = self.client.get(reverse("add_to_watched", args=[self.movie.id]))

        self.assertContains(page, SELECTED.format("en"))

    def test_a_first_review_follows_the_interface_language_chosen(self):
        UserProfile.objects.filter(user=self.user).update(language="fr")

        page = self.client.get(reverse("add_to_watched", args=[self.movie.id]))

        self.assertContains(page, SELECTED.format("fr"))

    def test_a_review_written_before_there_was_a_choice_is_offered_with_none(self):
        entry = self.log(review="Old words.")
        Watched.objects.filter(pk=entry.pk).update(language="")

        page = self.client.get(reverse("edit_watched", args=[entry.id]))

        self.assertContains(page, SELECTED.format(""))

    def test_a_language_nobody_knows_is_refused(self):
        response = self.client.post(
            reverse("add_to_watched", args=[self.movie.id]),
            {"watched_date": "2026-08-13", "review": "Words.", "language": "klingon"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertFalse(Watched.objects.filter(user=self.user, movie=self.movie).exists())
