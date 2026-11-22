"""Logging a movie: the rating and the review are optional and independent."""

import datetime
import re
import time

from django.contrib.auth.models import User
from django.contrib.messages import get_messages
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from movies.models import Movie, Watched
from movies.selectors import logged_entry


def complete_movie(**overrides):
    fields = {
        "tmdb_id": 550,
        "title": "Fight Club",
        "overview": "A ticking-time-bomb insomniac.",
        "release_date": "1999-10-15",
        "original_language": "en",
        "budget": "63000000",
        "runtime": "139",
        "tmdb_poster_path": "/poster.jpg",
        "tmdb_vote_average": 8.4,
        "tmdb_vote_count": 27000,
        "imdb_id": "tt0137523",
        "last_updated": int(time.time()),
    }
    fields.update(overrides)
    return Movie.objects.create(**fields)


class LogMovieTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.movie = complete_movie()
        cls.user = User.objects.create_user("viewer", password="pass-for-tests")
        cls.url = reverse("add_to_watched", args=[cls.movie.id])

    def setUp(self):
        self.client.force_login(self.user)

    def payload(self, **overrides):
        data = {"watched_date": "2026-08-10", "rating": "", "review": ""}
        data.update(overrides)
        return data

    def test_log_requires_authentication(self):
        self.client.logout()
        response = self.client.post(self.url, self.payload())
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("login"), response["Location"])
        self.assertFalse(Watched.objects.exists())

    def test_log_accepts_a_rating_without_a_review(self):
        self.client.post(self.url, self.payload(rating="4.5"))
        entry = Watched.objects.get(user=self.user, movie=self.movie)
        self.assertEqual(entry.rating, 4.5)
        self.assertEqual(entry.review, "")

    def test_log_accepts_a_review_without_a_rating(self):
        self.client.post(self.url, self.payload(review="All the pieces land."))
        entry = Watched.objects.get(user=self.user, movie=self.movie)
        self.assertIsNone(entry.rating)
        self.assertEqual(entry.review, "All the pieces land.")

    def test_log_accepts_neither_a_rating_nor_a_review(self):
        self.client.post(self.url, self.payload())
        entry = Watched.objects.get(user=self.user, movie=self.movie)
        self.assertIsNone(entry.rating)
        self.assertEqual(entry.review, "")

    def test_log_refuses_a_rating_off_the_scale(self):
        response = self.client.post(self.url, self.payload(rating="7.0"))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Watched.objects.exists())

    def test_log_returns_to_the_movie_page(self):
        response = self.client.post(self.url, self.payload(rating="2.0"))
        self.assertRedirects(response, reverse("movie_details", args=[self.movie.id]))

    def test_logging_a_movie_twice_edits_the_log_instead_of_adding_one(self):
        Watched.objects.create(
            user=self.user,
            movie=self.movie,
            watched_date=timezone.now() - datetime.timedelta(days=365),
            review="First time.",
        )
        self.client.post(self.url, self.payload(review="Second thoughts."))
        entries = Watched.objects.filter(user=self.user, movie=self.movie)
        self.assertEqual(entries.count(), 1)
        self.assertEqual(entries.first().review, "Second thoughts.")

    def test_the_form_reopens_the_log_the_member_already_wrote(self):
        Watched.objects.create(
            user=self.user,
            movie=self.movie,
            watched_date=timezone.now(),
            rating=4.0,
            review="Worth a second look.",
        )
        self.assertContains(self.client.get(self.url), "Worth a second look.")

    def test_marking_as_watched_does_not_pile_up_entries(self):
        url = reverse("add_watched", args=[self.movie.id])
        self.client.post(url)
        self.client.post(url)
        self.assertEqual(Watched.objects.filter(user=self.user, movie=self.movie).count(), 1)

    def test_a_log_expanded_from_an_old_counter_reopens_the_one_holding_the_review(self):
        # The 0016 migration left blank companions beside the real entry: the interface must reopen
        # the real one.
        kept = Watched.objects.create(
            user=self.user,
            movie=self.movie,
            watched_date=timezone.now(),
            rating=3.5,
            review="The one that counts.",
        )
        Watched.objects.create(user=self.user, movie=self.movie, watched_date=kept.watched_date)
        self.assertContains(self.client.get(self.url), "The one that counts.")


class EditViewingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.movie = complete_movie()
        cls.user = User.objects.create_user("viewer", password="pass-for-tests")
        cls.entry = Watched.objects.create(
            user=cls.user,
            movie=cls.movie,
            watched_date=timezone.now(),
            rating=4.0,
            review="Worth a second look.",
        )
        cls.url = reverse("edit_watched", args=[cls.entry.id])

    def setUp(self):
        self.client.force_login(self.user)

    def payload(self, **overrides):
        data = {"watched_date": "2026-08-10", "rating": "", "review": ""}
        data.update(overrides)
        return data

    def test_the_form_is_prefilled_with_the_viewing(self):
        response = self.client.get(self.url)
        self.assertContains(response, "Worth a second look.")
        body = response.content.decode()
        start = body.index('value="4.0"')
        self.assertIn("checked", body[start : body.index(">", start)])

    def test_editing_a_viewing_can_clear_its_rating(self):
        self.client.post(self.url, self.payload(review=self.entry.review))
        self.entry.refresh_from_db()
        self.assertIsNone(self.entry.rating)

    def test_editing_a_viewing_does_not_add_another(self):
        self.client.post(self.url, self.payload(review="Rewritten."))
        self.assertEqual(Watched.objects.filter(user=self.user, movie=self.movie).count(), 1)

    def test_a_member_cannot_edit_someone_elses_viewing(self):
        intruder = User.objects.create_user("intruder", password="pass-for-tests")
        self.client.force_login(intruder)
        self.assertEqual(self.client.get(self.url).status_code, 404)


class ReviewLengthTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.movie = complete_movie()
        cls.user = User.objects.create_user("viewer", password="pass-for-tests")

    def setUp(self):
        self.client.force_login(self.user)

    def save(self, review, entry=None):
        url = (
            reverse("edit_watched", args=[entry.id])
            if entry
            else reverse("add_to_watched", args=[self.movie.id])
        )
        return self.client.post(url, {"watched_date": "2026-08-10", "rating": "", "review": review})

    def brought(self, review):
        return Watched.objects.create(
            user=self.user,
            movie=self.movie,
            watched_date=timezone.make_aware(datetime.datetime(2026, 8, 10, 12)),
            review=review,
        )

    def test_a_review_written_here_is_two_thousand_characters_at_most(self):
        self.save("w" * 2001)
        self.assertFalse(Watched.objects.exists())

        self.save("w" * 2000)
        self.assertEqual(Watched.objects.get().review, "w" * 2000)

    def test_a_line_break_counts_as_one_character_as_in_the_browser(self):
        self.save("w" * 999 + "\r\n" + "w" * 1000)

        self.assertEqual(Watched.objects.get().review, "w" * 999 + "\n" + "w" * 1000)

    def test_a_longer_review_brought_from_elsewhere_may_shrink_never_grow(self):
        entry = self.brought("w" * 7000)

        self.save("w" * 7001, entry)
        entry.refresh_from_db()
        self.assertEqual(len(entry.review), 7000)

        self.save("w" * 6000, entry)
        entry.refresh_from_db()
        self.assertEqual(len(entry.review), 6000)

        self.save("w" * 6001, entry)
        entry.refresh_from_db()
        self.assertEqual(len(entry.review), 6000)

    def test_the_form_says_how_long_a_brought_review_may_stay(self):
        entry = self.brought("w" * 7000)

        response = self.client.get(reverse("edit_watched", args=[entry.id]))

        self.assertContains(response, 'maxlength="7000"')
        self.assertContains(response, "7,000 characters at most")

    def test_an_emoji_counts_as_two_characters_as_in_the_browser(self):
        self.save("😀" + "w" * 1999)
        self.assertFalse(Watched.objects.exists())

        entry = self.brought("😀" * 5 + "w" * 2995)
        self.assertContains(
            self.client.get(reverse("edit_watched", args=[entry.id])), 'maxlength="3005"'
        )

        self.save("😀" * 5 + "w" * 2994, entry)
        entry.refresh_from_db()
        self.assertEqual(entry.review, "😀" * 5 + "w" * 2994)

    def test_saving_a_review_cut_after_a_space_untouched_changes_nothing(self):
        entry = self.brought("word " * 2000)

        response = self.save("word " * 2000, entry)

        entry.refresh_from_db()
        self.assertEqual(entry.review, "word " * 2000)
        self.assertEqual(
            [str(m) for m in get_messages(response.wsgi_request)], ["Nothing changed."]
        )

    def test_saving_a_review_untouched_keeps_the_line_breaks_it_was_stored_with(self):
        entry = self.brought("One.\r\nTwo.")

        response = self.save("One.\r\nTwo.", entry)

        entry.refresh_from_db()
        self.assertEqual(entry.review, "One.\r\nTwo.")
        self.assertEqual(
            [str(m) for m in get_messages(response.wsgi_request)], ["Nothing changed."]
        )


class OneGradePerTitleTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.movie = complete_movie()
        cls.user = User.objects.create_user("viewer", password="pass-for-tests")

    def setUp(self):
        self.client.force_login(self.user)
        self.first = Watched.objects.create(
            user=self.user,
            movie=self.movie,
            watched_date=timezone.now() - datetime.timedelta(days=700),
        )
        self.rewatch = Watched.objects.create(
            user=self.user,
            movie=self.movie,
            watched_date=timezone.now() - datetime.timedelta(days=10),
        )

    def edit(self, entry, **fields):
        data = {"watched_date": "", "rating": "", "review": ""}
        if entry.watched_date is not None:
            data["watched_date"] = timezone.localdate(entry.watched_date).isoformat()
        return self.client.post(reverse("edit_watched", args=[entry.id]), data | fields)

    def test_a_grade_given_on_a_rewatch_lands_on_the_first_viewing(self):
        self.edit(self.rewatch, rating="4.5", review="Better the second time.")

        self.first.refresh_from_db()
        self.rewatch.refresh_from_db()
        self.assertEqual((self.first.rating, self.first.review), (4.5, "Better the second time."))
        self.assertEqual((self.rewatch.rating, self.rewatch.review), (None, ""))

    def test_the_rewatch_form_shows_the_grade_of_the_title(self):
        Watched.objects.filter(pk=self.first.pk).update(rating=3.0, review="Held by the first.")

        response = self.client.get(reverse("edit_watched", args=[self.rewatch.id]))

        self.assertContains(response, "Held by the first.")

    def test_saving_a_rewatch_untouched_keeps_the_grade_of_the_title(self):
        Watched.objects.filter(pk=self.first.pk).update(rating=3.0, review="Held by the first.")

        self.edit(self.rewatch, rating="3.0", review="Held by the first.")

        self.first.refresh_from_db()
        self.assertEqual((self.first.rating, self.first.review), (3.0, "Held by the first."))
        self.assertFalse(Watched.objects.filter(pk=self.rewatch.pk, rating__isnull=False).exists())

    def test_the_log_form_grades_the_first_viewing(self):
        self.client.post(
            reverse("add_to_watched", args=[self.movie.id]),
            {
                "watched_date": timezone.localdate(self.rewatch.watched_date).isoformat(),
                "rating": "2.0",
                "review": "",
            },
        )

        self.first.refresh_from_db()
        self.assertEqual(self.first.rating, 2.0)
        self.assertEqual(
            Watched.objects.filter(user=self.user, movie=self.movie, rating__isnull=False).count(),
            1,
        )

    def test_the_log_form_reopens_the_first_viewing_and_leaves_the_rewatch_alone(self):
        first_day = timezone.localdate(self.first.watched_date).isoformat()
        rewatched_on = self.rewatch.watched_date

        self.client.post(
            reverse("add_to_watched", args=[self.movie.id]),
            {"watched_date": first_day, "rating": "3.5", "review": ""},
        )

        self.first.refresh_from_db()
        self.rewatch.refresh_from_db()
        self.assertEqual(self.first.rating, 3.5)
        self.assertEqual(self.rewatch.watched_date, rewatched_on)

    def test_a_grade_already_held_by_a_later_viewing_is_not_given_a_second_home(self):
        # What an import does when it writes an earlier viewing beside a graded one.
        Watched.objects.filter(pk=self.rewatch.pk).update(rating=5.0)

        self.assertEqual(logged_entry(self.movie, self.user), self.rewatch)
        self.edit(self.first, rating="4.0")

        graded = Watched.objects.filter(user=self.user, movie=self.movie, rating__isnull=False)
        self.assertEqual(list(graded.values_list("pk", "rating")), [(self.first.pk, 4.0)])

    def test_once_the_first_viewing_is_gone_the_next_one_holds_no_grade(self):
        Watched.objects.filter(pk=self.first.pk).update(rating=3.0)
        self.first.delete()

        self.edit(self.rewatch, rating="5.0")

        self.rewatch.refresh_from_db()
        self.assertEqual(self.rewatch.rating, 5.0)


@override_settings(TIME_ZONE="Europe/Paris")
class LoggedDateTests(TestCase):
    """The date box must round-trip a log without moving it."""

    @classmethod
    def setUpTestData(cls):
        cls.movie = complete_movie()
        cls.user = User.objects.create_user("viewer", password="pass-for-tests")
        # 22:30 UTC is half past midnight the next day in Paris.
        cls.watched_at = datetime.datetime(2026, 8, 10, 22, 30, tzinfo=datetime.UTC)
        cls.entry = Watched.objects.create(
            user=cls.user, movie=cls.movie, watched_date=cls.watched_at
        )
        cls.url = reverse("edit_watched", args=[cls.entry.id])

    def setUp(self):
        self.client.force_login(self.user)

    def rendered_date(self, **extra):
        body = self.client.get(self.url, **extra).content.decode()
        return re.search(r'name="watched_date" value="([^"]*)"', body).group(1)

    def test_the_date_box_is_filled_in_the_timezone_the_log_is_shown_in(self):
        # Month first: the viewer has chosen no country and reads in English.
        self.assertEqual(self.rendered_date(), "08/11/2026")

    def test_saving_a_viewing_untouched_leaves_it_where_it_was(self):
        self.client.post(
            self.url,
            {"watched_date": self.rendered_date(), "rating": "", "review": ""},
        )
        self.entry.refresh_from_db()
        self.assertEqual(self.entry.watched_date, self.watched_at)


class RemoveViewingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.movie = complete_movie()
        cls.user = User.objects.create_user("viewer", password="pass-for-tests")
        cls.entry = Watched.objects.create(
            user=cls.user, movie=cls.movie, watched_date=timezone.now()
        )
        cls.url = reverse("remove_watched", args=[cls.entry.id])

    def test_removing_a_viewing_needs_a_post(self):
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(self.url).status_code, 405)
        self.assertTrue(Watched.objects.exists())

    def test_removing_a_viewing_needs_authentication(self):
        self.assertEqual(self.client.post(self.url).status_code, 302)
        self.assertTrue(Watched.objects.exists())

    def test_a_member_cannot_remove_someone_elses_viewing(self):
        intruder = User.objects.create_user("intruder", password="pass-for-tests")
        self.client.force_login(intruder)
        self.assertEqual(self.client.post(self.url).status_code, 404)
        self.assertTrue(Watched.objects.exists())

    def test_removing_one_viewing_keeps_the_others(self):
        other = Watched.objects.create(
            user=self.user, movie=self.movie, watched_date=timezone.now()
        )
        self.client.force_login(self.user)
        self.client.post(self.url)
        self.assertEqual([e.pk for e in Watched.objects.all()], [other.pk])
