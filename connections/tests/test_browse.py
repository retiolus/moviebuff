"""The address a member reads their own server at, and the link built from it.

This is the one address in the whole app that nothing here ever dials, and every
test below is some consequence of that. It is refused by the guard that protects
the fetching road — plain http, a private range, a name no resolver outside the
house knows — and all three of those are what a home media server actually is. So
it has a guard of its own, asking the only question left: whether the string can
be put in an ``href`` without running as script in the member's own page.

The link it builds carries no identifier belonging to their server, because there
is none to carry. It carries what this catalogue knows, and the resolving happens
on the far side inside the member's own session — which is why a button can be
offered for a title nobody here knows is there.
"""

import json

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from connections import services
from connections.browse import open_link, safe_browse_url
from connections.models import MediaServerConnection
from movies.tests.test_logging import complete_movie
from tv.models import TvEpisode, TvSeason, TvShow

PANEL = reverse("bring_from", args=["jellyfin"])
CLAIM = reverse("plugin_claim")
HOME = "http://192.168.1.10:8096"


class SafeBrowseUrlTests(SimpleTestCase):
    def test_a_home_address_the_fetching_guard_would_refuse_is_kept(self):
        # The whole reason this guard exists. Plain http, a private range and a
        # port: refused outright where a token would travel, and the ordinary
        # case here, where nothing does.
        self.assertEqual(safe_browse_url(HOME), HOME)

    def test_a_single_label_name_is_kept(self):
        self.assertEqual(safe_browse_url("http://jellyfin:8096/"), "http://jellyfin:8096")

    def test_a_scheme_that_runs_rather_than_navigates_is_refused(self):
        # Drawn into a link on the member's own page, so this is not a matter of
        # taste: the alternative is script running as them.
        for hostile in ("javascript:alert(1)", "data:text/html,<script>", "vbscript:x"):
            self.assertEqual(safe_browse_url(hostile), "")

    def test_an_address_without_a_scheme_is_refused(self):
        # "//evil.example" would inherit whichever scheme the page was served
        # over and point at somebody else entirely.
        for shapeless in ("//evil.example", "jellyfin.example.org", ""):
            self.assertEqual(safe_browse_url(shapeless), "")

    def test_an_address_carrying_credentials_is_refused(self):
        self.assertEqual(safe_browse_url("http://casey:hunter2@192.168.1.10:8096"), "")

    def test_a_query_and_a_fragment_are_dropped(self):
        # What comes back is a base the open link appends to, so anything already
        # hanging off it would put the parameters where nothing looks for them.
        self.assertEqual(safe_browse_url(f"{HOME}/web/#/home.html?x=1"), f"{HOME}/web")

    def test_something_longer_than_the_column_is_refused(self):
        self.assertEqual(safe_browse_url(f"http://{'a' * 300}.example"), "")


class OpenLinkTests(SimpleTestCase):
    def test_a_film_is_asked_for_by_the_numbers_this_catalogue_holds(self):
        link = open_link(HOME, "movie", title="The Matrix", ids={"tmdb": 603, "imdb": "tt0133093"})
        self.assertEqual(link["source"], "jellyfin")
        self.assertTrue(link["url"].startswith(f"{HOME}/web/index.html?"))
        self.assertIn("moviebuff_open=movie", link["url"])
        self.assertIn("tmdb=603", link["url"])
        self.assertIn("imdb=tt0133093", link["url"])

    def test_an_episode_is_asked_for_by_its_show_and_its_place_under_it(self):
        # Never by a number of its own: TMDB gives a season nothing that can be
        # dereferenced, and media servers file episodes under whichever provider
        # the library was built from. Both sides already agree what S02E05 means.
        link = open_link(HOME, "episode", ids={"tmdb": 1668}, season=2, episode=5)
        self.assertIn("moviebuff_open=episode", link["url"])
        self.assertIn("season=2", link["url"])
        self.assertIn("episode=5", link["url"])

    def test_a_title_with_nothing_to_ask_with_gets_no_link(self):
        # A button that could only ever fail teaches a member the feature is
        # broken, which is worse than no button.
        self.assertIsNone(open_link(HOME, "movie", ids={"tmdb": None, "imdb": ""}))

    def test_no_address_means_no_link(self):
        self.assertIsNone(open_link("", "movie", ids={"tmdb": 603}))
        self.assertIsNone(open_link("javascript:alert(1)", "movie", ids={"tmdb": 603}))

    def test_a_kind_nothing_on_the_far_side_resolves_gets_no_link(self):
        self.assertIsNone(open_link(HOME, "collection", ids={"tmdb": 603}))


class BindingRemembersTheAddressTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.member = get_user_model().objects.create_user(username="casey", password="secret")

    def setUp(self):
        self.connection = MediaServerConnection.objects.create(user=self.member)

    def claim(self, **named):
        code = services.open_binding(self.connection)
        body = {"code": code, "user_id": "abc", "user_name": "casey"}
        body.update(named)
        return self.client.post(CLAIM, data=json.dumps(body), content_type="application/json")

    def test_the_server_says_where_it_was_reached_and_it_is_kept(self):
        # Nobody types this: the binding is pressed in the member's own browser,
        # so their server reads the address off the request it is answering.
        self.assertEqual(self.claim(browse_url=f"{HOME}/").status_code, 200)
        self.connection.refresh_from_db()
        self.assertEqual(self.connection.browse_url, HOME)

    def test_an_older_plugin_saying_nothing_does_not_wipe_what_is_there(self):
        MediaServerConnection.objects.filter(pk=self.connection.pk).update(browse_url=HOME)
        self.assertEqual(self.claim().status_code, 200)
        self.connection.refresh_from_db()
        self.assertEqual(self.connection.browse_url, HOME)

    def test_what_a_claim_says_is_judged_before_it_is_kept(self):
        # The caller here has proved nothing but eight characters, and what is
        # done with this later is to draw it into a link on the member's page.
        self.assertEqual(self.claim(browse_url="javascript:alert(1)").status_code, 200)
        self.connection.refresh_from_db()
        self.assertEqual(self.connection.browse_url, "")


class SayingWhereYouWatchTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.member = get_user_model().objects.create_user(username="casey", password="secret")

    def setUp(self):
        # Linked: where a member watches is set from the settings of a server that
        # has spoken, which is the only kind the page draws them for.
        self.connection = MediaServerConnection.objects.create(
            user=self.member, remote_user_name="kaonashi"
        )
        self.client.force_login(self.member)

    def saving(self, said):
        return self.client.post(
            reverse("connection_browse", args=[self.connection.pk]), {"browse_url": said}
        )

    def test_a_member_can_say_where_they_watch(self):
        self.assertRedirects(self.saving(HOME), PANEL)
        self.connection.refresh_from_db()
        self.assertEqual(self.connection.browse_url, HOME)

    def test_an_empty_field_is_how_they_ask_for_no_link(self):
        MediaServerConnection.objects.filter(pk=self.connection.pk).update(browse_url=HOME)
        self.assertRedirects(self.saving(""), PANEL)
        self.connection.refresh_from_db()
        self.assertEqual(self.connection.browse_url, "")

    def test_something_a_browser_cannot_open_comes_back_beside_the_field(self):
        response = self.saving("javascript:alert(1)")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "http:// or https://")
        self.connection.refresh_from_db()
        self.assertEqual(self.connection.browse_url, "")

    def test_somebody_else_s_connection_is_not_theirs_to_point_anywhere(self):
        stranger = get_user_model().objects.create_user(username="alex", password="secret")
        theirs = MediaServerConnection.objects.create(user=stranger)
        response = self.client.post(
            reverse("connection_browse", args=[theirs.pk]), {"browse_url": HOME}
        )
        self.assertEqual(response.status_code, 404)
        theirs.refresh_from_db()
        self.assertEqual(theirs.browse_url, "")


class TheLinkOnAPageTests(TestCase):
    """Whose link it is, and what it says on the four pages that draw one.

    The reader is the whole question. A link to a machine in somebody's living
    room means nothing to anybody else, and drawing it for a visitor would
    publish, on the strength of a film they logged, the fact that this member
    runs a media server at that address.
    """

    @classmethod
    def setUpTestData(cls):
        cls.member = get_user_model().objects.create_user(username="casey", password="secret")
        MediaServerConnection.objects.create(user=cls.member, browse_url=HOME)
        cls.movie = complete_movie()
        cls.show = TvShow.objects.create(tmdb_id=1399, title="Game of Thrones")
        cls.season = TvSeason.objects.create(show=cls.show, season_number=2, name="Season 2")
        cls.episode = TvEpisode.objects.create(
            season=cls.season, episode_number=5, name="The Ghost of Harrenhal"
        )

    def test_a_film_page_offers_the_reader_their_own_server(self):
        self.client.force_login(self.member)
        response = self.client.get(self.movie.get_absolute_url())
        self.assertContains(response, f"{HOME}/web/index.html?")
        self.assertContains(response, "moviebuff_open=movie")

    def test_a_season_page_names_the_season(self):
        self.client.force_login(self.member)
        response = self.client.get(self.season.get_absolute_url())
        self.assertContains(response, "moviebuff_open=season")
        self.assertContains(response, "season=2")

    def test_an_episode_page_names_both_numbers(self):
        self.client.force_login(self.member)
        response = self.client.get(self.episode.get_absolute_url())
        self.assertContains(response, "moviebuff_open=episode")
        self.assertContains(response, "season=2")
        self.assertContains(response, "episode=5")

    def test_nobody_else_is_told_where_this_member_watches(self):
        stranger = get_user_model().objects.create_user(username="alex", password="secret")
        self.client.force_login(stranger)
        self.assertNotContains(self.client.get(self.movie.get_absolute_url()), HOME)

    def test_a_visitor_signed_in_to_nothing_sees_the_row_it_always_saw(self):
        response = self.client.get(self.movie.get_absolute_url())
        self.assertNotContains(response, HOME)
        # The row itself is untouched: what was there before is still there.
        self.assertContains(response, "themoviedb.org/movie/550")

    def test_a_connection_with_no_address_offers_nothing(self):
        # Which is every connection made with an API key: nothing is running on
        # the far side to answer what the link asks, so no link is drawn.
        MediaServerConnection.objects.filter(user=self.member).update(browse_url="")
        self.client.force_login(self.member)
        self.assertNotContains(self.client.get(self.movie.get_absolute_url()), "moviebuff_open")
