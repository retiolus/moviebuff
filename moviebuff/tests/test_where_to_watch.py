"""Where a reader can watch a title, as a film's or a series' page draws it."""

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from connections.models import MediaServerConnection
from moviebuff.where_to_watch import watch_offers
from movies.tests.test_logging import complete_movie
from tv.models import TvEpisode, TvSeason, TvShow
from users.models import UserProfile

HOME = "http://192.168.1.10:8096"

PROVIDERS = {
    "FR": [
        {"name": "Netflix", "logo": "/netflix.png", "free": False},
        {"name": "arte.tv", "logo": "/arte.png", "free": True},
    ],
    "US": [{"name": "Hulu", "logo": "/hulu.png", "free": False}],
}


class WatchOffersTests(SimpleTestCase):
    def test_a_row_stored_before_logos_were_kept_still_names_its_services(self):
        self.assertEqual(
            watch_offers({"FR": ["Netflix"]}, "fr"),
            [{"name": "Netflix", "logo": "", "free": False}],
        )

    def test_a_country_nothing_was_stored_for_offers_nothing(self):
        self.assertEqual(watch_offers(PROVIDERS, "JP"), [])
        self.assertEqual(watch_offers({}, "FR"), [])


class WhereToWatchRowTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.member = get_user_model().objects.create_user(username="casey", password="secret")
        UserProfile.objects.update_or_create(user=cls.member, defaults={"country": "FR"})
        cls.movie = complete_movie(watch_providers=PROVIDERS)
        cls.bare = complete_movie(tmdb_id=551, title="Nothing streams this")
        cls.show = TvShow.objects.create(
            tmdb_id=1399, title="Game of Thrones", watch_providers=PROVIDERS
        )
        cls.season = TvSeason.objects.create(show=cls.show, season_number=2)
        cls.episode = TvEpisode.objects.create(season=cls.season, episode_number=5)
        cls.series_pages = (
            reverse("tv_show", args=[cls.show.id]),
            cls.season.get_absolute_url(),
            cls.episode.get_absolute_url(),
        )

    def test_a_film_page_shows_the_reader_s_country_and_leads_to_tmdb(self):
        self.client.force_login(self.member)

        response = self.client.get(self.movie.get_absolute_url())

        self.assertContains(response, "Where to watch")
        self.assertContains(response, "https://image.tmdb.org/t/p/w92/netflix.png")
        self.assertContains(response, 'alt="Netflix, with a subscription"')
        self.assertContains(response, 'alt="arte.tv, free"')
        self.assertContains(response, "https://www.themoviedb.org/movie/550/watch?locale=FR")
        self.assertContains(response, "Data by JustWatch")
        self.assertNotContains(response, "Hulu")

    def test_a_series_season_and_episode_draw_the_series_row(self):
        # TMDB lists services for a whole series, so a season and an episode are
        # offered where their series streams.
        self.client.force_login(self.member)

        for page in self.series_pages:
            with self.subTest(page=page):
                response = self.client.get(page)
                self.assertContains(response, "https://www.themoviedb.org/tv/1399/watch?locale=FR")
                self.assertContains(response, 'alt="arte.tv, free"')

    def test_a_visitor_is_shown_the_country_of_their_language(self):
        # The suite reads English, which stands for the United States.
        for page in (self.movie.get_absolute_url(), *self.series_pages):
            with self.subTest(page=page):
                response = self.client.get(page)
                self.assertContains(response, 'alt="Hulu, with a subscription"')
                self.assertNotContains(response, "Netflix")

    def test_a_title_on_nothing_here_has_no_row(self):
        self.client.force_login(self.member)

        response = self.client.get(self.bare.get_absolute_url())

        self.assertNotContains(response, "Where to watch")
        self.assertNotContains(response, "JustWatch")

    def test_the_reader_s_own_server_leads_the_row_and_only_there(self):
        MediaServerConnection.objects.create(user=self.member, browse_url=HOME)
        self.client.force_login(self.member)

        pages = zip(
            (self.movie.get_absolute_url(), *self.series_pages),
            ("movie", "show", "season", "episode"),
            strict=True,
        )
        for page, level in pages:
            with self.subTest(page=page):
                body = self.client.get(page).content.decode()
                row = body[body.index('class="where-to-watch small"') :]
                self.assertEqual(body.count(f"{HOME}/web/index.html"), 1)
                self.assertLess(row.index(HOME), row.index("image.tmdb.org"))
                self.assertLess(row.index(HOME), row.index('class="more-at small"'))
                self.assertIn(f"moviebuff_open={level}", row[: row.index("image.tmdb.org")])

    def test_the_reader_s_own_server_is_offered_where_nothing_streams_it(self):
        MediaServerConnection.objects.create(user=self.member, browse_url=HOME)
        self.client.force_login(self.member)

        response = self.client.get(self.bare.get_absolute_url())

        self.assertContains(response, "Where to watch")
        self.assertContains(response, "moviebuff_open=movie", count=1)
        self.assertNotContains(response, "JustWatch")

    def test_nobody_else_is_offered_this_member_s_server(self):
        MediaServerConnection.objects.create(user=self.member, browse_url=HOME)
        stranger = get_user_model().objects.create_user(username="alex", password="secret")
        self.client.force_login(stranger)

        for page in (self.movie.get_absolute_url(), *self.series_pages):
            with self.subTest(page=page):
                self.assertNotContains(self.client.get(page), HOME)

    def test_a_row_stored_before_logos_were_kept_names_its_services(self):
        old = complete_movie(tmdb_id=552, title="Kept by name", watch_providers={"FR": ["Netflix"]})
        self.client.force_login(self.member)

        response = self.client.get(old.get_absolute_url())

        self.assertContains(response, ">Netflix</span>")
        self.assertContains(response, "Netflix, with a subscription</span>")
