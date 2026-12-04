"""Where a new member starts: the first sign-in, the welcome page, and an empty library."""

from datetime import timedelta
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from connections.models import MediaServerConnection
from fedi.audience import Visibility
from imports.models import ImportJob
from moviebuff.welcome import POSTERS, invitation_posters, library_is_empty, tiles
from movies.models import Movie, Watched, Watchlist
from tv.models import TvProgress, TvShow, TvWatch, TvWatchlist
from users.models import Restriction

PASSWORD = "a long enough passphrase"
FEDERATED = override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")


def a_film(number: int) -> Movie:
    return Movie.objects.create(
        title=f"Film {number}", overview="", tmdb_id=number, tmdb_poster_path=f"/{number}.jpg"
    )


@FEDERATED
class FirstSignInTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.member = get_user_model().objects.create_user("newcomer", password=PASSWORD)

    def sign_in(self, query=""):
        return self.client.post(
            reverse("login") + query, {"username": "newcomer", "password": PASSWORD}
        )

    def test_the_first_sign_in_lands_on_the_welcome_page_and_the_next_one_does_not(self):
        self.assertRedirects(self.sign_in(), reverse("welcome"))
        self.client.logout()

        self.assertRedirects(
            self.sign_in(), settings.LOGIN_REDIRECT_URL, fetch_redirect_response=False
        )

    def test_a_first_sign_in_asked_to_go_somewhere_goes_there(self):
        response = self.sign_in("?next=/search/")

        self.assertRedirects(response, "/search/", fetch_redirect_response=False)


@FEDERATED
class WelcomePageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.inviter = User.objects.create_user("camille", password=PASSWORD)
        cls.member = User.objects.create_user("newcomer", password=PASSWORD)

    def setUp(self):
        self.client.force_login(self.member)

    def invited_by(self, inviter):
        profile = self.member.userprofile
        profile.invited_by = inviter
        profile.save(update_fields=["invited_by"])

    def test_it_asks_to_sign_in_first(self):
        self.client.logout()

        response = self.client.get(reverse("welcome"))

        self.assertRedirects(response, f"{reverse('login')}?next={reverse('welcome')}")

    def test_it_offers_every_service_once_a_search_and_a_way_out(self):
        response = self.client.get(reverse("welcome"))

        self.assertContains(response, 'placeholder="a movie, a series, an actor…"')
        self.assertContains(response, f'class="welcome-later" href="{reverse("home")}"')
        for key in ("jellyfin", "letterboxd", "mal"):
            self.assertContains(
                response, f'href="{reverse("bring_from", args=[key])}?from=welcome"', count=1
            )
        self.assertNotContains(response, reverse("follow_user", args=["camille"]))

    def test_whoever_invited_the_member_is_offered_to_be_followed(self):
        self.invited_by(self.inviter)

        response = self.client.get(reverse("welcome"))

        self.assertContains(response, reverse("follow_user", args=["camille"]))
        self.assertContains(response, f'name="next" value="{reverse("welcome")}"')
        self.assertContains(response, f'<a href="{reverse("actor", args=["camille"])}">')

    def test_an_inviter_the_moderators_hold_back_is_not_offered(self):
        self.invited_by(self.inviter)
        for restriction in Restriction.values:
            with self.subTest(restriction):
                profile = self.inviter.userprofile
                profile.restriction = restriction
                profile.save(update_fields=["restriction"])

                response = self.client.get(reverse("welcome"))

                self.assertNotContains(response, reverse("follow_user", args=["camille"]))

    def test_following_from_it_comes_back_to_it(self):
        self.invited_by(self.inviter)

        response = self.client.post(
            reverse("follow_user", args=["camille"]), {"next": reverse("welcome")}
        )

        self.assertRedirects(response, reverse("welcome"))
        self.assertTrue(self.member.fediactor.following.filter(state="accepted").exists())

    def test_a_service_opened_from_it_leads_back_to_it(self):
        page = reverse("bring_from", args=["letterboxd"])

        self.client.get(f"{page}?from=welcome")
        response = self.client.get(page)

        self.assertContains(response, f'href="{reverse("welcome")}"')


@FEDERATED
class TilesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.member = get_user_model().objects.create_user("newcomer", password=PASSWORD)

    def test_a_service_that_both_imports_and_reports_is_one_tile(self):
        keys = [tile.key for tile in tiles(self.member)]

        self.assertEqual(sorted(keys), sorted(set(keys)))
        self.assertIn("jellyfin", keys)
        self.assertIn("letterboxd", keys)

    def test_a_connection_not_linked_yet_says_what_its_last_import_did(self):
        ImportJob.objects.create(user=self.member, source="jellyfin", state=ImportJob.FAILED)
        MediaServerConnection.objects.create(user=self.member)

        jellyfin = next(tile for tile in tiles(self.member) if tile.key == "jellyfin")

        self.assertFalse(jellyfin.linked)
        self.assertEqual(jellyfin.line, "The last import stopped")

    def test_a_linked_connection_speaks_for_its_tile_over_an_old_import(self):
        ImportJob.objects.create(user=self.member, source="jellyfin", state=ImportJob.DONE)
        MediaServerConnection.objects.create(user=self.member, remote_user_name="kaonashi")

        jellyfin = next(tile for tile in tiles(self.member) if tile.key == "jellyfin")

        self.assertTrue(jellyfin.linked)
        self.assertNotIn("Imported", jellyfin.line)


@FEDERATED
class EmptyLibraryTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.member = User.objects.create_user("newcomer", password=PASSWORD)
        cls.visitor = User.objects.create_user("visitor", password=PASSWORD)
        cls.film = a_film(1)
        cls.show = TvShow.objects.create(tmdb_id=2, title="A Series")

    def shelf(self, tab="watched"):
        return self.client.get(f"{reverse('actor', args=['newcomer'])}?tab={tab}")

    def test_an_empty_library_offers_where_to_begin_on_each_shelf(self):
        self.client.force_login(self.member)
        for tab in ("watching", "watched", "watchlist"):
            with self.subTest(tab):
                response = self.shelf(tab)

                self.assertContains(response, 'class="svc-tiles"')
                self.assertContains(response, 'class="input-group start-search"')
                self.assertContains(response, "?from=library")

    def test_only_its_owner_is_offered_it(self):
        self.client.force_login(self.visitor)

        self.assertNotContains(self.shelf(), 'class="svc-tiles"')

    def test_what_begins_a_library_ends_the_offer(self):
        beginnings = {
            "a viewing": lambda: Watched.objects.create(
                user=self.member, movie=self.film, watched_date=timezone.now()
            ),
            "a film to watch": lambda: Watchlist.objects.create(user=self.member, movie=self.film),
            "a series to watch": lambda: TvWatchlist.objects.create(
                user=self.member, show=self.show
            ),
            "a series seen": lambda: TvWatch.objects.create(
                user=self.member, show=self.show, watched_date=timezone.now()
            ),
            "a series under way": lambda: TvProgress.objects.create(
                user=self.member, show=self.show, state=TvProgress.WATCHING
            ),
            "an import under way": lambda: ImportJob.objects.create(
                user=self.member, source="letterboxd", state=ImportJob.REVIEW
            ),
            "a connection": lambda: MediaServerConnection.objects.create(user=self.member),
        }
        self.client.force_login(self.member)
        for name, begin in beginnings.items():
            with self.subTest(name):
                row = begin()

                self.assertFalse(library_is_empty(self.member))
                self.assertNotContains(self.shelf("watching"), 'class="svc-tiles"')
                row.delete()

    def test_what_was_taken_back_or_is_over_does_not_end_it(self):
        Watchlist.objects.create(user=self.member, movie=self.film, removed_at=timezone.now())
        ImportJob.objects.create(user=self.member, source="letterboxd", state=ImportJob.DONE)
        ImportJob.objects.create(user=self.member, source="mal", state=ImportJob.FAILED)

        self.assertTrue(library_is_empty(self.member))

    def test_whether_it_is_empty_is_one_query(self):
        with self.assertNumQueries(1):
            library_is_empty(self.member)

    # Outside the recap's window, whose banner reads more.
    @patch("recap.context_processors.banner", lambda user, today: None)
    def test_an_empty_library_is_drawn_in_a_fixed_number_of_queries(self):
        self.client.force_login(self.member)
        self.shelf()

        with self.assertNumQueries(38):
            self.shelf()

    def test_it_costs_two_queries_more_than_any_other_empty_shelf(self):
        # The services' state, read once for the imports and once for the connections.
        self.client.force_login(self.member)
        self.shelf()
        with CaptureQueriesContext(connection) as empty_library:
            self.shelf()
        Watchlist.objects.create(user=self.member, movie=self.film)
        with CaptureQueriesContext(connection) as empty_shelf:
            self.shelf()

        self.assertEqual(len(empty_library) - len(empty_shelf), 2)


@FEDERATED
class InvitationPostersTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.inviter = User.objects.create_user("camille", password=PASSWORD)
        cls.others = [User.objects.create_user(f"member{n}", password=PASSWORD) for n in range(3)]
        cls.films = [a_film(n) for n in range(1, 9)]

    def seen(self, member, film, *, days_ago=1, visibility=Visibility.PUBLIC):
        return Watched.objects.create(
            user=member,
            movie=film,
            watched_date=timezone.now() - timedelta(days=days_ago),
            visibility=visibility,
        )

    def test_the_inviters_last_public_films_newest_first(self):
        for days, film in enumerate(self.films[:6]):
            self.seen(self.inviter, film, days_ago=days + 1)
        self.seen(self.inviter, self.films[6], days_ago=0, visibility=Visibility.FOLLOWERS)
        taken_back = self.seen(self.inviter, self.films[7], days_ago=0)
        Watched.all_viewings.filter(pk=taken_back.pk).update(removed_at=timezone.now())

        self.assertEqual(invitation_posters(self.inviter), self.films[:POSTERS])

    def test_too_few_of_their_own_shows_what_is_most_seen_here_instead(self):
        self.seen(self.inviter, self.films[0])
        for member in self.others[:2]:
            self.seen(member, self.films[0])
            self.seen(member, self.films[1])
        for _rewatch in range(3):
            self.seen(self.others[0], self.films[1])
        self.seen(self.others[0], self.films[2], days_ago=400)
        self.seen(self.others[0], self.films[3], visibility=Visibility.DIRECT)
        held_back = self.others[2]
        held_back.userprofile.restriction = Restriction.LIMITED
        held_back.userprofile.save(update_fields=["restriction"])
        self.seen(held_back, self.films[4])

        self.assertEqual(invitation_posters(self.inviter), [self.films[0], self.films[1]])
