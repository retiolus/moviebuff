"""What the film page shows about a film, its ratings and its reviews."""

import uuid

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from fedi.models import FediActivity
from fedi.utils_actor import ensure_activitypub_identity
from movies.models import Watched
from movies.selectors import film_reviews, member_rating
from movies.templatetags.movie_tags import stars
from movies.tests.test_logging import complete_movie


class MemberRatingTests(TestCase):
    def setUp(self):
        self.movie = complete_movie()

    def rate(self, username, rating):
        user = User.objects.create_user(username, password='pass-for-tests')
        Watched.objects.create(
            user=user, movie=self.movie, watched_date=timezone.now(), rating=rating
        )

    def test_a_film_nobody_rated_has_no_average(self):
        average, count = member_rating(self.movie)
        self.assertIsNone(average)
        self.assertEqual(count, 0)

    def test_unrated_logs_are_left_out_of_the_average(self):
        self.rate('a', 4.0)
        self.rate('b', 5.0)
        self.rate('c', None)
        average, count = member_rating(self.movie)
        self.assertEqual(average, 4.5)
        self.assertEqual(count, 2)


class FilmReviewsTests(TestCase):
    def setUp(self):
        self.movie = complete_movie()
        self.author = User.objects.create_user('author', password='pass-for-tests')
        self.reader = User.objects.create_user('reader', password='pass-for-tests')

    def test_a_log_without_a_review_is_not_a_review(self):
        Watched.objects.create(
            user=self.author, movie=self.movie, watched_date=timezone.now(), rating=4.0
        )
        self.assertEqual(film_reviews(self.movie).count(), 0)

    def test_reviews_can_exclude_one_member(self):
        Watched.objects.create(
            user=self.author,
            movie=self.movie,
            watched_date=timezone.now(),
            review='Blistering.',
        )
        self.assertEqual(film_reviews(self.movie).count(), 1)
        self.assertEqual(film_reviews(self.movie, exclude_user=self.author).count(), 0)


class FilmPageTests(TestCase):
    def setUp(self):
        self.movie = complete_movie()
        self.user = User.objects.create_user('viewer', password='pass-for-tests')
        self.url = reverse('movie_details', args=[self.movie.id])

    def test_a_visitor_is_invited_to_log_in_rather_than_to_log(self):
        response = self.client.get(self.url)
        self.assertContains(response, 'Log in to track this film')
        self.assertNotContains(response, 'film-log-dialog')

    def test_a_member_gets_the_log_dialog_and_a_link_that_works_without_it(self):
        self.client.force_login(self.user)
        response = self.client.get(self.url)
        self.assertContains(response, 'id="film-log-dialog"')
        log_url = reverse('add_to_watched', args=[self.movie.id])
        self.assertContains(response, f'href="{log_url}"')

    def test_the_viewer_sees_their_own_review_first(self):
        other = User.objects.create_user('other', password='pass-for-tests')
        Watched.objects.create(
            user=other,
            movie=self.movie,
            watched_date=timezone.now(),
            review='Theirs.',
        )
        Watched.objects.create(
            user=self.user,
            movie=self.movie,
            watched_date=timezone.now(),
            review='Mine.',
        )
        self.client.force_login(self.user)
        response = self.client.get(self.url)
        body = response.content.decode()
        reviews = body[body.index('film-reviews-title') : body.index('film-log-dialog')]
        self.assertLess(reviews.index('Mine.'), reviews.index('Theirs.'))
        self.assertEqual(reviews.count('Mine.'), 1)


class MovieDetailsWatchedTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="user", password="pass")
        ensure_activitypub_identity(self.user, expose=True)
        self.actor = self.user.fediactor
        self.movie = complete_movie(tmdb_id=1, title="Test Movie", runtime="0")
        self.client.login(username="user", password="pass")

    def test_the_panel_offers_to_log_the_film_when_it_is_not_watched(self):
        response = self.client.get(reverse("movie_details", args=[self.movie.id]))
        self.assertContains(response, "Just mark as watched")
        self.assertNotContains(response, "Delete your log")

    def test_the_panel_offers_to_delete_the_log_once_the_film_is_watched(self):
        Watched.objects.create(user=self.user, movie=self.movie, watched_date=timezone.now())
        response = self.client.get(reverse("movie_details", args=[self.movie.id]))
        self.assertContains(response, "Delete your log")
        self.assertNotContains(response, "Just mark as watched")

    def test_a_runtime_tmdb_does_not_know_is_not_printed_as_zero_minutes(self):
        response = self.client.get(reverse("movie_details", args=[self.movie.id]))
        self.assertNotContains(response, "0 mins")

    def test_the_own_review_carries_its_reply_count(self):
        watched = Watched.objects.create(
            user=self.user,
            movie=self.movie,
            watched_date=timezone.now(),
            review="Nice",
        )
        note_id = f"https://example.com/notes/{uuid.uuid4()}"
        payload = {
            "@context": ["https://www.w3.org/ns/activitystreams"],
            "id": f"https://example.com/activity/{uuid.uuid4()}",
            "type": "Create",
            "actor": self.actor.actor_id,
            "object": {
                "id": note_id,
                "type": "Note",
                "content": "Nice",
                "url": f"https://example.com/movies/details/{self.movie.id}",
            },
        }
        act = FediActivity.objects.create(
            actor=self.actor, ap_id=payload["id"], type="Create", payload=payload
        )
        watched.activity = act
        watched.ap_object_id = note_id
        watched.save()

        response = self.client.get(reverse("movie_details", args=[self.movie.id]))

        self.assertContains(response, "0 replies")


class StarsTests(TestCase):
    def test_no_rating_draws_no_star(self):
        self.assertEqual(stars(None)['icons'], [])

    def test_a_half_rating_draws_a_half_star(self):
        self.assertEqual(
            stars(4.5)['icons'],
            ['star-fill'] * 4 + ['star-half'],
        )

    def test_a_ten_point_scale_is_brought_back_to_five_stars(self):
        self.assertEqual(stars(8.0, out_of=10)['icons'], ['star-fill'] * 4 + ['star'])

    def test_stars_never_claim_more_than_the_rating_gives(self):
        self.assertEqual(stars(4.75)['icons'], ['star-fill'] * 4 + ['star-half'])

    def test_a_full_rating_draws_five_full_stars(self):
        self.assertEqual(stars(5.0)['icons'], ['star-fill'] * 5)
