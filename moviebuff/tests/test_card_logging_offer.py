"""The offer a card makes about the title it names."""

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from moviebuff.shelves import offer_logging
from movies.models import Movie, Watched, Watchlist
from tv.models import TvSeason, TvShelf, TvShow


def card(kind, subject_id):
    return {"kind": kind, "subject_id": subject_id}


# Telling "the reader is alice" apart from "there is no reader".
NOBODY = object()


class OfferLoggingTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(username="alice", password="pwd")
        self.movie = Movie.objects.create(tmdb_id=1, title="The Movie", overview="")
        self.show = TvShow.objects.create(tmdb_id=2, title="Severance")
        self.season = TvSeason.objects.create(show=self.show, season_number=1)

    def offered(self, cards, user=NOBODY):
        offer_logging(cards, self.user if user is NOBODY else user)
        return [c["can_log"] for c in cards]

    def test_a_title_the_reader_has_nothing_on_is_offered(self):
        self.assertEqual(self.offered([card("movie", self.movie.id)]), [True])
        self.assertEqual(self.offered([card("show", self.show.id)]), [True])

    def test_a_film_already_logged_is_not_offered_again(self):
        # A button offering to mark it watched would lie about what it does.
        Watched.objects.create(
            user=self.user, movie=self.movie, watched_date=timezone.now()
        )
        self.assertEqual(self.offered([card("movie", self.movie.id)]), [False])

    def test_a_film_already_on_the_list_is_not_offered_either(self):
        Watchlist.objects.create(user=self.user, movie=self.movie)
        self.assertEqual(self.offered([card("movie", self.movie.id)]), [False])

    def test_a_series_on_a_shelf_is_not_offered(self):
        TvShelf.objects.create(user=self.user, show=self.show, state="watchlist")
        self.assertEqual(self.offered([card("show", self.show.id)]), [False])

    def test_a_season_is_judged_on_its_own_and_not_on_its_show(self):
        TvShelf.objects.create(user=self.user, show=self.show, state="watched")
        offers = self.offered(
            [card("show", self.show.id), card("season", self.season.id)]
        )
        self.assertEqual(offers, [False, True])

    def test_a_title_this_server_does_not_hold_is_never_offered(self):
        # There is nothing here to log: the card points at a peer's copy.
        self.assertEqual(self.offered([card("movie", None)]), [False])
        self.assertEqual(self.offered([{"kind": "", "subject_id": None}]), [False])

    def test_nobody_signed_in_is_offered_nothing(self):
        self.assertEqual(self.offered([card("movie", self.movie.id)], user=None), [False])

    def test_a_page_of_titles_is_answered_for_at_once(self):
        Watched.objects.create(
            user=self.user, movie=self.movie, watched_date=timezone.now()
        )
        other = Movie.objects.create(tmdb_id=3, title="Another", overview="")
        cards = [card("movie", self.movie.id), card("movie", other.id)]
        # Two shelves for the films plus nothing for the shows nobody named.
        with self.assertNumQueries(2):
            offer_logging(cards, self.user)
        self.assertEqual([c["can_log"] for c in cards], [False, True])


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class OfferOnTheCardTests(TestCase):
    def setUp(self):
        cache.clear()
        User = get_user_model()
        self.user = User.objects.create_user(username="alice", password="pwd")
        self.reader = User.objects.create_user(username="bob", password="pwd")
        # Nothing is published, and so nothing is drawn as a card, unless the
        # account whose page this is federates.
        profile = self.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        self.movie = Movie.objects.create(
            tmdb_id=1, title="The Movie", overview="", release_date="2020-01-01"
        )
        Watchlist.objects.create(user=self.user, movie=self.movie)
        self.page = f"/users/{self.user.username}?tab=activity"

    def test_a_reader_is_offered_the_two_things_worth_doing(self):
        self.client.login(username="bob", password="pwd")
        response = self.client.get(self.page)
        # The card is drawn at all, before anything is asserted about it.
        self.assertContains(response, "activity-card")
        self.assertContains(response, "Mark watched")
        self.assertContains(response, "Rate")

    def test_nobody_signed_in_is_offered_neither(self):
        response = self.client.get(self.page)
        self.assertContains(response, "activity-card")
        self.assertNotContains(response, "Mark watched")

    def test_a_reader_who_already_has_it_is_offered_neither(self):
        Watched.objects.create(
            user=self.reader, movie=self.movie, watched_date=timezone.now()
        )
        self.client.login(username="bob", password="pwd")
        response = self.client.get(self.page)
        self.assertContains(response, "activity-card")
        self.assertNotContains(response, "Mark watched")

    def test_marking_it_from_a_card_comes_back_to_the_card(self):
        self.client.login(username="bob", password="pwd")
        response = self.client.post(
            f"/movies/watched/simple/add/{self.movie.id}/", {"next": self.page}
        )
        self.assertIn(self.page, response["Location"])
        self.assertTrue(
            Watched.objects.filter(user=self.reader, movie=self.movie).exists()
        )

    def test_a_return_address_off_this_site_is_refused(self):
        self.client.login(username="bob", password="pwd")
        response = self.client.post(
            f"/movies/watched/simple/add/{self.movie.id}/",
            {"next": "https://elsewhere.example/phish"},
        )
        self.assertNotIn("elsewhere.example", response["Location"])
