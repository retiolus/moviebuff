"""A visitor who is not signed in reads what this server holds, and asks nobody else."""

from unittest.mock import patch
from urllib.parse import quote
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from fedi.models import FediActivity, FediRemoteActor
from moviebuff.throttle import log_in_first
from movies.models import Movie, Watched
from notifications.tests.harness import PUBLIC, a_member
from people.filmography import PAGE_CACHE_KEY
from people.models import Credit, Person
from tv.models import TvEpisode, TvSeason, TvShow

# Where this server reaches out, each patched where it is looked up.
DOORS = (
    "connectors.tmdb_connector.TMDbConnector.__init__",
    "connectors.rottentomatoes_connector.RottenTomatoesConnector.__init__",
    "connectors.radarr_ratings_connector.RadarrRatingsConnector.__init__",
    "fedi.views.discover_actor",
    "users.views.discover_actor",
    "fedi.services.links.fetch_ap_object",
    "fedi.views._queue",
    "fedi.tasks._queue",
)


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class VisitorsStayLocalTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        # Held, but never read whole from TMDB: a member opening it would read it.
        cls.film = Movie.objects.create(tmdb_id=550, title="Fight Club", overview="")
        cls.show = TvShow.objects.create(tmdb_id=95396, title="Severance")
        cls.season = TvSeason.objects.create(show=cls.show, season_number=1)
        cls.episode = TvEpisode.objects.create(season=cls.season, episode_number=1)
        cls.person = Person.objects.create(tmdb_id=819, name="Edward Norton")
        Credit.objects.create(
            person=cls.person, movie=cls.film, role=Credit.Role.CAST, character="Narrator"
        )
        Credit.objects.create(
            person=cls.person,
            show=cls.show,
            role=Credit.Role.CREW,
            job="Director",
            department="Directing",
        )
        cls.peer = FediRemoteActor.objects.create(
            id="https://remote.example/users/bob",
            username="bob",
            host="remote.example",
            display_name="Bob",
            last_synced_at=None,
        )

    def setUp(self):
        cache.clear()
        self.knocks = []
        for door in DOORS:
            patcher = patch(door, side_effect=self._knock(door))
            patcher.start()
            self.addCleanup(patcher.stop)

    def _knock(self, door):
        def knocked(*args, **kwargs):
            self.knocks.append(door)
            raise AssertionError(f"a visitor reached out through {door}")

        return knocked

    def assertNobodyAsked(self):
        self.assertEqual(self.knocks, [])

    def test_a_title_s_pages_are_drawn_from_what_is_held(self):
        for url in (
            self.film.get_absolute_url(),
            self.show.get_absolute_url(),
            self.season.get_absolute_url(),
            self.episode.get_absolute_url(),
            reverse("movie_ratings", args=[self.film.id]),
            reverse("tv_ratings", args=["show", self.show.id]),
            reverse("tv_ratings", args=["episode", self.episode.id]),
        ):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 200)
        self.assertNobodyAsked()
        self.assertIsNone(Movie.objects.get(pk=self.film.pk).last_updated)

    def test_the_landing_page_is_drawn_from_what_is_held(self):
        # Graded by enough members to draw both the fan and the latest grades.
        members = [a_member(f"member{number}") for number in range(4)]
        for number in range(5):
            film = Movie.objects.create(
                tmdb_id=900 + number, title=f"Held {number}", overview="", tmdb_poster_path="/h.jpg"
            )
            for member in members[:2] if number else members:
                Watched.objects.create(
                    user=member,
                    movie=film,
                    rating=4.0,
                    watched_date=timezone.now(),
                    graded_at=timezone.now(),
                )

        response = self.client.get(reverse("home"))

        self.assertContains(response, "Highest rated by members")
        self.assertContains(response, "Rated by members")
        self.assertNobodyAsked()

    def test_the_feeds_and_a_post_are_drawn_from_what_is_held(self):
        member = a_member("alice")
        note_uuid = uuid4()
        note_id = f"https://example.com/notes/{note_uuid}"
        FediActivity.objects.create(
            actor=member.fediactor,
            ap_id=f"https://example.com/activities/{uuid4()}",
            type="Create",
            visibility="public",
            payload={
                "type": "Create",
                "actor": member.fediactor.actor_id,
                "to": [PUBLIC],
                "object": {
                    "id": note_id,
                    "type": "Note",
                    "attributedTo": member.fediactor.actor_id,
                    "to": [PUBLIC],
                    "content": "<p>Watched Fight Club. #rewatch</p>",
                    # Held without a summary: a member's page would fill it from TMDB.
                    "movie": {"tmdb_id": 550},
                    "published": "2026-11-11T20:00:00+00:00",
                },
            },
        )
        for url in (
            reverse("local_timeline"),
            reverse("network_timeline"),
            reverse("tag_timeline", args=["rewatch"]),
            f"/notes/{note_uuid}",
        ):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 200)
        self.assertNobodyAsked()

    def test_a_title_s_page_does_not_ask_for_its_outside_scores(self):
        response = self.client.get(self.film.get_absolute_url())
        self.assertNotContains(response, reverse("movie_ratings", args=[self.film.id]))

    def test_what_is_not_held_opens_after_signing_in(self):
        for name, args in (
            ("handle_movie_redirect", [1241132]),
            ("tv_tmdb_redirect", [1399]),
            ("person_tmdb", [287]),
            ("remote_profile", ["remote.example", "carol"]),
            ("tv_season", [self.show.id, 2]),
        ):
            with self.subTest(name=name):
                url = reverse(name, args=args)
                response = self.client.get(url)
                self.assertRedirects(response, log_in_first(url), fetch_redirect_response=False)
        self.assertNobodyAsked()
        self.assertFalse(Movie.objects.filter(tmdb_id=1241132).exists())
        self.assertFalse(FediRemoteActor.objects.filter(username="carol").exists())

    def test_what_is_held_still_opens_by_its_tmdb_number(self):
        response = self.client.get(reverse("handle_movie_redirect", args=[550]))
        self.assertRedirects(response, self.film.get_absolute_url(), fetch_redirect_response=False)
        self.assertNobodyAsked()

    def test_a_person_s_page_shows_the_titles_held_here(self):
        response = self.client.get(self.person.get_absolute_url())

        self.assertContains(response, "Fight Club")
        self.assertContains(response, "Narrator")
        self.assertContains(response, "Severance")
        self.assertNotContains(response, "could not be read")
        self.assertNobodyAsked()

    def test_a_filmography_a_member_had_read_is_shown_with_its_strangers_behind_sign_in(self):
        cache.set(
            PAGE_CACHE_KEY.format(tmdb_id=819, language="en"),
            {
                "biography": "Born in Boston.",
                "works": [
                    work("movie", 550, "Fight Club"),
                    work("movie", 1241132, "Not Here Yet"),
                ],
            },
        )
        stranger = reverse("handle_movie_redirect", args=[1241132])

        response = self.client.get(self.person.get_absolute_url())

        self.assertContains(response, "Born in Boston.")
        held = reverse("handle_movie_redirect", args=[550])
        self.assertContains(response, f'href="{held}" class=')
        self.assertContains(response, f'href="{log_in_first(stranger)}" rel="nofollow"')
        self.assertNobodyAsked()

    def test_the_search_finds_what_is_held(self):
        for url in (
            f"{reverse('search')}?q=fight",
            f"{reverse('search')}?q=fight+1999",
            f"{reverse('search')}?q=norton&type=person",
            f"{reverse('search_suggest')}?q=fight",
        ):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 200)
        self.assertContains(self.client.get(f"{reverse('search')}?q=fight"), "Fight Club")
        self.assertContains(self.client.get(f"{reverse('search')}?q=edward"), "Edward Norton")
        self.assertContains(self.client.get(f"{reverse('search_suggest')}?q=sever"), "Severance")
        self.assertNobodyAsked()
        self.assertFalse(Movie.objects.filter(tmdb_id=1241132).exists())

    def test_a_tmdb_link_to_what_is_not_held_opens_after_signing_in(self):
        url = f"{reverse('search')}?q=https://www.themoviedb.org/movie/1241132"

        response = self.client.get(url)

        door = reverse("handle_movie_redirect", args=[1241132])
        self.assertRedirects(response, door, fetch_redirect_response=False)
        self.assertNobodyAsked()
        self.assertFalse(Movie.objects.filter(tmdb_id=1241132).exists())

    def test_the_search_matches_names_and_puts_the_one_named_exactly_first(self):
        Movie.objects.create(
            tmdb_id=1,
            title="Popular",
            overview="",
            tmdb_vote_count=9000,
            translations={"en": {"overview": "Her story, fighting."}},
        )
        Movie.objects.create(
            tmdb_id=2,
            title="Club",
            overview="",
            tmdb_vote_count=1,
            translations={"fr": {"title": "Fight"}},
        )

        Movie.objects.create(tmdb_id=3, title="Fight", overview="", tmdb_vote_count=0)

        found = self.client.get(f"{reverse('search')}?q=fight").context["page_obj"]

        self.assertEqual([card["tmdb_id"] for card in found], [3, 2, 550])

    def test_a_visitor_s_search_is_counted(self):
        with patch("moviebuff.search.may_search", return_value=False):
            response = self.client.get(f"{reverse('search')}?q=fight")
        self.assertContains(response, "Too many searches at once")
        self.assertNotContains(response, "Fight Club")

    def test_an_account_elsewhere_the_server_does_not_know_is_looked_up_after_signing_in(self):
        url = f"{reverse('search')}?q=%40carol%40remote.example"
        response = self.client.get(url)
        self.assertRedirects(response, log_in_first(url), fetch_redirect_response=False)
        self.assertNobodyAsked()

    def test_an_account_elsewhere_already_known_is_shown_without_asking_its_server(self):
        response = self.client.get(reverse("remote_profile", args=["remote.example", "bob"]))
        self.assertEqual(response.status_code, 200)
        self.assertNobodyAsked()

    def test_a_member_still_reaches_out(self):
        self.client.force_login(get_user_model().objects.create_user(username="alice"))
        with patch("fedi.views._queue") as queued, patch("fedi.tasks._queue"):
            self.client.get(reverse("remote_profile", args=["remote.example", "bob"]))
        queued.assert_called_once()


@override_settings(REGISTRATION_MODE="open")
class LogInForMoreTests(TestCase):
    """Where a visitor is shown only what is held, one line says signing in shows the rest."""

    @classmethod
    def setUpTestData(cls):
        cls.film = Movie.objects.create(tmdb_id=550, title="Fight Club", overview="")
        cls.person = Person.objects.create(tmdb_id=819, name="Edward Norton")
        Credit.objects.create(person=cls.person, movie=cls.film, role=Credit.Role.CAST)

    def setUp(self):
        cache.clear()

    def test_the_pages_showing_only_what_is_held_say_so(self):
        for url in (
            f"{reverse('search')}?q=fight",
            self.person.get_absolute_url(),
            self.film.get_absolute_url(),
        ):
            with self.subTest(url=url):
                response = self.client.get(url)
                log_in = f"{reverse('login')}?next={quote(url, safe='/')}"
                self.assertContains(response, f'<a href="{log_in}">Log in</a> or')
                self.assertContains(response, "create an account</a> to see everything.")

    def test_the_suggestions_end_on_it(self):
        response = self.client.get(f"{reverse('search_suggest')}?q=fight")
        search = f"{reverse('search')}?q=fight"
        self.assertContains(response, f'href="{log_in_first(search)}">Log in to see everything')

    @override_settings(REGISTRATION_MODE="closed")
    def test_where_nobody_may_join_it_offers_only_to_log_in(self):
        response = self.client.get(self.person.get_absolute_url())
        self.assertContains(response, "</a> to see everything.")
        self.assertNotContains(response, "create an account</a>")

    def test_a_filmography_a_member_had_read_needs_no_line(self):
        cache.set(PAGE_CACHE_KEY.format(tmdb_id=819, language="en"), {"works": []})
        self.assertNotContains(self.client.get(self.person.get_absolute_url()), "to see everything")

    def test_a_member_never_sees_it(self):
        self.client.force_login(get_user_model().objects.create_user(username="alice"))
        with patch("moviebuff.catalogue_search.TMDbConnector"), patch("movies.views.refresh_movie"):
            for url in (f"{reverse('search')}?q=fight", self.film.get_absolute_url()):
                with self.subTest(url=url):
                    self.assertNotContains(self.client.get(url), "to see everything")


def work(kind, tmdb_id, title):
    return {
        "kind": kind,
        "tmdb_id": tmdb_id,
        "title": title,
        "date": "1999-10-15",
        "poster_path": "",
        "department": "Acting",
        "character": "",
        "job": "",
        "genres": [],
        "votes": 1,
        "vote_average": 8.0,
    }
