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
        data = {'watched_date': '2026-08-10', 'rating': '', 'review': ''}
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

    def test_log_refuses_a_rating_off_the_scale(self):
        response = self.client.post(self.url, self.payload(rating='7.0'))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Watched.objects.exists())

    def test_log_returns_to_the_film_page(self):
        response = self.client.post(self.url, self.payload(rating='2.0'))
        self.assertRedirects(response, reverse('movie_details', args=[self.movie.id]))

    def test_logging_a_film_again_records_a_second_viewing(self):
        Watched.objects.create(
            user=self.user,
            movie=self.movie,
            watched_date=timezone.now() - datetime.timedelta(days=365),
            review='First time.',
        )
        self.client.post(self.url, self.payload(review='Second thoughts.'))
        entries = Watched.objects.filter(user=self.user, movie=self.movie)
        self.assertEqual(entries.count(), 2)
        self.assertEqual([e.review for e in entries], ['Second thoughts.', 'First time.'])

    def test_the_form_starts_empty_even_when_the_film_was_already_logged(self):
        Watched.objects.create(
            user=self.user,
            movie=self.movie,
            watched_date=timezone.now(),
            rating=4.0,
            review='Worth a second look.',
        )
        response = self.client.get(self.url)
        body = response.content.decode()[response.content.decode().index('id="log-title"') :]
        self.assertNotIn('Worth a second look.', body)


class EditViewingTests(TestCase):
    def setUp(self):
        self.movie = complete_movie()
        self.user = User.objects.create_user('viewer', password='pass-for-tests')
        self.entry = Watched.objects.create(
            user=self.user,
            movie=self.movie,
            watched_date=timezone.now(),
            rating=4.0,
            review='Worth a second look.',
        )
        self.url = reverse('edit_watched', args=[self.entry.id])
        self.client.force_login(self.user)

    def payload(self, **overrides):
        data = {'watched_date': '2026-08-10', 'rating': '', 'review': ''}
        data.update(overrides)
        return data

    def test_the_form_is_prefilled_with_the_viewing(self):
        response = self.client.get(self.url)
        self.assertContains(response, 'Worth a second look.')
        body = response.content.decode()
        start = body.index('value="4.0"')
        self.assertIn('checked', body[start : body.index('>', start)])

    def test_editing_a_viewing_can_clear_its_rating(self):
        self.client.post(self.url, self.payload(review=self.entry.review))
        self.entry.refresh_from_db()
        self.assertIsNone(self.entry.rating)

    def test_editing_a_viewing_does_not_add_another(self):
        self.client.post(self.url, self.payload(review='Rewritten.'))
        self.assertEqual(Watched.objects.filter(user=self.user, movie=self.movie).count(), 1)

    def test_a_member_cannot_edit_someone_elses_viewing(self):
        intruder = User.objects.create_user('intruder', password='pass-for-tests')
        self.client.force_login(intruder)
        self.assertEqual(self.client.get(self.url).status_code, 404)


@override_settings(TIME_ZONE='Europe/Paris')
class LoggedDateTests(TestCase):
    """The date box must round-trip a log without moving it."""

    def setUp(self):
        self.movie = complete_movie()
        self.user = User.objects.create_user('viewer', password='pass-for-tests')
        # 22:30 UTC is half past midnight the next day in Paris.
        self.watched_at = datetime.datetime(2026, 8, 10, 22, 30, tzinfo=datetime.UTC)
        self.entry = Watched.objects.create(
            user=self.user, movie=self.movie, watched_date=self.watched_at
        )
        self.url = reverse('edit_watched', args=[self.entry.id])
        self.client.force_login(self.user)

    def rendered_date(self, **extra):
        body = self.client.get(self.url, **extra).content.decode()
        return re.search(r'name="watched_date" value="([^"]*)"', body).group(1)

    def test_the_date_box_is_filled_in_the_timezone_the_log_is_shown_in(self):
        self.assertEqual(self.rendered_date(), '2026-08-11')

    def test_saving_a_viewing_untouched_leaves_it_where_it_was(self):
        self.client.post(
            self.url,
            {'watched_date': self.rendered_date(), 'rating': '', 'review': ''},
        )
        self.entry.refresh_from_db()
        self.assertEqual(self.entry.watched_date, self.watched_at)

    def test_the_date_box_keeps_the_iso_format_the_browser_expects(self):
        # A date input only ever accepts yyyy-mm-dd, whatever the translation.
        self.assertRegex(
            self.rendered_date(headers={'accept-language': 'fr'}), r'^\d{4}-\d{2}-\d{2}$'
        )


class RemoveViewingTests(TestCase):
    def setUp(self):
        self.movie = complete_movie()
        self.user = User.objects.create_user('viewer', password='pass-for-tests')
        self.entry = Watched.objects.create(
            user=self.user, movie=self.movie, watched_date=timezone.now()
        )
        self.url = reverse('remove_watched', args=[self.entry.id])

    def test_removing_a_viewing_needs_a_post(self):
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(self.url).status_code, 405)
        self.assertTrue(Watched.objects.exists())

    def test_removing_a_viewing_needs_authentication(self):
        self.assertEqual(self.client.post(self.url).status_code, 302)
        self.assertTrue(Watched.objects.exists())

    def test_a_member_cannot_remove_someone_elses_viewing(self):
        intruder = User.objects.create_user('intruder', password='pass-for-tests')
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
