"""Logging a film: the rating and the review are optional and independent."""

import datetime
import re
import time

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from movies.models import Movie, Watched


def complete_movie(**overrides):
    """Return a film TMDB has nothing left to add to, so no view refetches it."""
    fields = {
        'tmdb_id': 550,
        'title': 'Fight Club',
        'overview': 'A ticking-time-bomb insomniac.',
        'release_date': '1999-10-15',
        'original_language': 'en',
        'budget': '63000000',
        'runtime': '139',
        'tmdb_poster_path': '/poster.jpg',
        'tmdb_vote_average': 8.4,
        'tmdb_vote_count': 27000,
        'imdb_id': 'tt0137523',
        'last_updated': int(time.time()),
    }
    fields.update(overrides)
    return Movie.objects.create(**fields)


class LogFilmTests(TestCase):
    def setUp(self):
        self.movie = complete_movie()
        self.user = User.objects.create_user('viewer', password='pass-for-tests')
        self.url = reverse('add_to_watched', args=[self.movie.id])
        self.client.force_login(self.user)

    def payload(self, **overrides):
        data = {'watched_date': '2026-08-10', 'watched_time': '', 'rating': '', 'review': ''}
        data.update(overrides)
        return data

    def test_log_requires_authentication(self):
        self.client.logout()
        response = self.client.post(self.url, self.payload())
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse('login'), response['Location'])
        self.assertFalse(Watched.objects.exists())

    def test_log_accepts_a_rating_without_a_review(self):
        self.client.post(self.url, self.payload(rating='4.5'))
        entry = Watched.objects.get(user=self.user, movie=self.movie)
        self.assertEqual(entry.rating, 4.5)
        self.assertEqual(entry.review, '')

    def test_log_accepts_a_review_without_a_rating(self):
        self.client.post(self.url, self.payload(review='All the pieces land.'))
        entry = Watched.objects.get(user=self.user, movie=self.movie)
        self.assertIsNone(entry.rating)
        self.assertEqual(entry.review, 'All the pieces land.')

    def test_log_accepts_neither_a_rating_nor_a_review(self):
        self.client.post(self.url, self.payload())
        entry = Watched.objects.get(user=self.user, movie=self.movie)
        self.assertIsNone(entry.rating)
        self.assertEqual(entry.review, '')

    def test_log_clears_a_rating_that_was_set(self):
        Watched.objects.create(
            user=self.user, movie=self.movie, watched_date=timezone.now(), rating=3.0
        )
        self.client.post(self.url, self.payload(rating=''))
        self.assertIsNone(Watched.objects.get(user=self.user, movie=self.movie).rating)

    def test_log_refuses_a_rating_off_the_scale(self):
        response = self.client.post(self.url, self.payload(rating='7.0'))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Watched.objects.exists())

    def test_log_returns_to_the_film_page(self):
        response = self.client.post(self.url, self.payload(rating='2.0'))
        self.assertRedirects(response, reverse('movie_details', args=[self.movie.id]))

    def test_rewatch_increments_the_count_of_an_existing_log(self):
        Watched.objects.create(
            user=self.user, movie=self.movie, watched_date=timezone.now(), rewatch_count=2
        )
        self.client.post(self.url, self.payload(is_rewatch='on'))
        self.assertEqual(Watched.objects.get(user=self.user).rewatch_count, 3)

    def test_logging_again_without_the_rewatch_box_keeps_one_entry(self):
        Watched.objects.create(
            user=self.user, movie=self.movie, watched_date=timezone.now(), rewatch_count=2
        )
        self.client.post(self.url, self.payload(review='Second thoughts.'))
        entries = Watched.objects.filter(user=self.user, movie=self.movie)
        self.assertEqual(entries.count(), 1)
        self.assertEqual(entries.first().rewatch_count, 2)

    def test_the_form_is_prefilled_with_the_existing_log(self):
        Watched.objects.create(
            user=self.user,
            movie=self.movie,
            watched_date=timezone.now(),
            rating=4.0,
            review='Worth a second look.',
        )
        response = self.client.get(self.url)
        self.assertContains(response, 'Worth a second look.')
        body = response.content.decode()
        start = body.index('value="4.0"')
        self.assertIn('checked', body[start : body.index('>', start)])


@override_settings(TIME_ZONE='Europe/Paris')
class LoggedDateTests(TestCase):
    """The date and time boxes must round-trip a log without moving it."""

    def setUp(self):
        self.movie = complete_movie()
        self.user = User.objects.create_user('viewer', password='pass-for-tests')
        self.url = reverse('add_to_watched', args=[self.movie.id])
        self.client.force_login(self.user)

    def rendered_values(self, **extra):
        body = self.client.get(self.url, **extra).content.decode()
        return (
            re.search(r'name="watched_date" value="([^"]*)"', body).group(1),
            re.search(r'name="watched_time" value="([^"]*)"', body).group(1),
        )

    def test_the_date_box_is_filled_in_the_timezone_the_log_is_shown_in(self):
        # 22:30 UTC is half past midnight the next day in Paris.
        Watched.objects.create(
            user=self.user,
            movie=self.movie,
            watched_date=datetime.datetime(2026, 8, 10, 22, 30, tzinfo=datetime.UTC),
        )
        self.assertEqual(self.rendered_values(), ('2026-08-11', '00:30'))

    def test_saving_a_log_untouched_leaves_it_where_it_was(self):
        watched_at = datetime.datetime(2026, 8, 10, 22, 30, tzinfo=datetime.UTC)
        Watched.objects.create(user=self.user, movie=self.movie, watched_date=watched_at)
        date, at = self.rendered_values()

        self.client.post(
            self.url,
            {'watched_date': date, 'watched_time': at, 'rating': '', 'review': ''},
        )

        self.assertEqual(Watched.objects.get(user=self.user).watched_date, watched_at)

    def test_the_date_box_keeps_the_iso_format_the_browser_expects(self):
        # A date input only ever accepts yyyy-mm-dd, whatever the translation.
        Watched.objects.create(
            user=self.user,
            movie=self.movie,
            watched_date=datetime.datetime(2026, 8, 10, 22, 30, tzinfo=datetime.UTC),
        )
        date, at = self.rendered_values(headers={'accept-language': 'fr'})
        self.assertRegex(date, r'^\d{4}-\d{2}-\d{2}$')
        self.assertRegex(at, r'^\d{2}:\d{2}$')


class RemoveLogTests(TestCase):
    def setUp(self):
        self.movie = complete_movie()
        self.user = User.objects.create_user('viewer', password='pass-for-tests')
        self.url = reverse('remove_watched', args=[self.movie.id])
        Watched.objects.create(user=self.user, movie=self.movie, watched_date=timezone.now())

    def test_removing_a_log_needs_a_post(self):
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(self.url).status_code, 405)
        self.assertTrue(Watched.objects.exists())

    def test_removing_a_log_needs_authentication(self):
        self.assertEqual(self.client.post(self.url).status_code, 302)
        self.assertTrue(Watched.objects.exists())

    def test_removing_a_log_leaves_other_members_alone(self):
        other = User.objects.create_user('other', password='pass-for-tests')
        Watched.objects.create(user=other, movie=self.movie, watched_date=timezone.now())
        self.client.force_login(self.user)
        self.client.post(self.url)
        self.assertEqual(Watched.objects.filter(movie=self.movie).count(), 1)
