"""A film review its author marked as a spoiler, here and on the wire."""

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from fedi.models import FediActivity
from movies.models import Watched
from movies.tests.test_logging import complete_movie

TICKED = r'<input[^>]*name="spoiler"[^>]*checked'


class ReviewMarkedAsSpoilerTests(TestCase):
    """An author can say their own review gives the film away."""

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("alice", password="pwd")
        cls.movie = complete_movie()

    def setUp(self):
        self.client.force_login(self.user)

    def log(self, **fields):
        return self.client.post(
            reverse("add_to_watched", args=[self.movie.id]),
            {"watched_date": "2026-08-13", "rating": "", **fields},
        )

    def entry(self):
        return Watched.objects.get(user=self.user, movie=self.movie)

    def test_logging_a_film_keeps_the_spoiler_box(self):
        self.log(review="Tyler is him.", spoiler="on")

        self.assertTrue(self.entry().spoiler)

    def test_a_spoiler_with_no_words_is_no_spoiler(self):
        self.log(review="", spoiler="on")

        self.assertFalse(self.entry().spoiler)

    def test_the_box_is_offered_ticked_when_it_was(self):
        self.log(review="Tyler is him.", spoiler="on")

        response = self.client.get(reverse("edit_watched", args=[self.entry().id]))

        self.assertRegex(response.content.decode(), TICKED)

    def test_unticking_it_while_editing_takes_it_off(self):
        self.log(review="Tyler is him.", spoiler="on")

        self.client.post(
            reverse("edit_watched", args=[self.entry().id]),
            {"watched_date": "2026-08-13", "rating": "", "review": "Tyler is him."},
        )

        self.assertFalse(self.entry().spoiler)


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class SpoilerOnTheWireTests(TestCase):
    """A film review its author marked as a spoiler travels under a content warning."""

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("alice", password="pwd")
        # Not read back: its release date is still the string it was given, as
        # a film catalogued in the same request holds it.
        cls.movie = complete_movie()

    def note(self):
        activity = FediActivity.objects.filter(actor=self.user.fediactor).latest("created_at")
        return activity.payload["object"], activity

    def logged(self, **fields):
        return Watched.objects.create(
            user=self.user,
            movie=self.movie,
            watched_date=timezone.now(),
            review="Tyler is him.",
            **fields,
        )

    def test_the_note_is_folded_under_the_film_it_spoils(self):
        self.logged(spoiler=True)

        note, activity = self.note()
        self.assertEqual(note["summary"], "Spoiler: Fight Club (1999)")
        self.assertIs(note["sensitive"], True)
        self.assertEqual(activity.payload["@context"][1]["sensitive"], "as:sensitive")

    def test_a_review_not_marked_carries_no_warning(self):
        self.logged()

        note, _activity = self.note()
        self.assertNotIn("summary", note)
        self.assertNotIn("sensitive", note)

    def test_a_grade_alone_carries_no_warning(self):
        Watched.objects.create(
            user=self.user, movie=self.movie, watched_date=timezone.now(), rating=4.0, spoiler=True
        )

        note, _activity = self.note()
        self.assertNotIn("summary", note)

    def test_ticking_the_box_alone_rewrites_the_note_with_its_warning(self):
        entry = self.logged()

        entry.spoiler = True
        entry.save()

        note, activity = self.note()
        self.assertEqual(activity.type, "Update")
        self.assertEqual(note["summary"], "Spoiler: Fight Club (1999)")

    def test_unticking_the_box_updates_the_note_without_its_warning(self):
        entry = self.logged(spoiler=True)

        entry.spoiler = False
        entry.save()

        note, activity = self.note()
        self.assertEqual(activity.type, "Update")
        self.assertNotIn("summary", note)

    def test_other_readers_see_it_folded_on_the_film_page(self):
        self.logged(spoiler=True)
        self.client.force_login(get_user_model().objects.create_user("bob", password="pwd"))

        response = self.client.get(reverse("movie_details", args=[self.movie.id]))

        self.assertContains(response, "Marked as a spoiler by its author")
        self.assertContains(response, '<details class="activity-spoiler mb-1">')

    def test_the_author_reads_their_own_review_open(self):
        self.logged(spoiler=True)
        self.client.force_login(self.user)

        response = self.client.get(reverse("movie_details", args=[self.movie.id]))

        self.assertContains(response, "Tyler is him.")
        self.assertNotContains(response, "Marked as a spoiler by its author")
        # Open, but not as if it were unmarked: the glyph says the others see it folded.
        self.assertContains(response, 'title="Marked as a spoiler"')

    def test_others_get_no_glyph_beside_the_fold(self):
        self.logged(spoiler=True)
        self.client.force_login(get_user_model().objects.create_user("bob", password="pwd"))

        response = self.client.get(reverse("movie_details", args=[self.movie.id]))

        self.assertNotContains(response, 'title="Marked as a spoiler"')

    def test_the_post_s_own_page_folds_it_under_its_warning(self):
        entry = self.logged(spoiler=True)
        self.client.force_login(get_user_model().objects.create_user("bob", password="pwd"))

        response = self.client.get(entry.ap_object_id.removeprefix("https://example.com"))

        self.assertContains(response, 'class="activity-spoiler"')
        self.assertContains(response, "Spoiler: Fight Club (1999)")
