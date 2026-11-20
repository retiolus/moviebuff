"""Where a page says it is, and whether the way back can be walked.

A trail is drawn only where a page sits under another one: a season in its
series, an episode in its season, a form under the title it was opened from, a
list among its owner's lists, a page of the settings or of the administration.
A film, a series, a person, an account or a post sits under nothing — it is
reached by a search or a link — and a trail starting at the search said
otherwise.

These tests read the trail off the rendered page rather than the context, since
a step that is not a link is the fault being guarded against and only the markup
shows it.
"""

import datetime
from html.parser import HTMLParser

from django.contrib.auth import get_user_model
from django.template import Context, Template, TemplateSyntaxError
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from fedi.models import FediActivity, FediRemoteActivity, FediRemoteActor
from lists.models import List
from moderation.tests.harness import a_superuser
from moviebuff.shelf_rows import CORRECTION_WINDOW
from movies.models import Movie, Watched, Watchlist
from people.models import Person
from tv.models import TvEpisode, TvSeason, TvShow


class _Trail(HTMLParser):
    """Read the steps of a rendered breadcrumb, in order."""

    def __init__(self):
        super().__init__()
        self.steps = []
        self._in_trail = False
        self._in_step = False
        self._label = []
        self._url = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "nav" and "app-breadcrumb" in (attrs.get("class") or ""):
            self._in_trail = True
        elif self._in_trail and tag == "li":
            self._in_step, self._label, self._url = True, [], None
        elif self._in_step and tag == "a":
            self._url = attrs.get("href")

    def handle_endtag(self, tag):
        if tag == "li" and self._in_step:
            self.steps.append(("".join(self._label).strip(), self._url))
            self._in_step = False
        elif tag == "nav":
            self._in_trail = False

    def handle_data(self, data):
        if self._in_step:
            self._label.append(data)


def trail_of(response):
    """The breadcrumb of a page as (label, url), the url None where there is none."""
    parser = _Trail()
    parser.feed(response.content.decode())
    return parser.steps


def render(template, **context):
    return Template("{% load trail %}" + template).render(Context(context))


class CrumbsTagTests(SimpleTestCase):
    def test_a_trail_with_no_ancestor_is_not_drawn(self):
        out = Template(
            "{% include 'moviebuff/components/breadcrumb.html' with crumbs=steps current='Here' %}"
        ).render(Context({"steps": []}))

        self.assertNotIn("app-breadcrumb", out)

    def test_a_trail_is_a_landmark_naming_the_page_it_ends_on(self):
        out = Template(
            "{% include 'moviebuff/components/breadcrumb.html' with crumbs=steps current='Here' %}"
        ).render(Context({"steps": [{"url": "/a/", "label": "A"}]}))

        self.assertIn(
            '<nav class="app-breadcrumb" id="app-breadcrumb" aria-label="Breadcrumb">', out
        )
        self.assertIn('aria-current="page"><span>Here</span>', out)

    def test_arguments_are_read_as_a_url_and_a_label_per_ancestor(self):
        out = render(
            "{% crumbs '/a/' 'A' '/b/' 'B' as steps %}"
            "{% for step in steps %}{{ step.label }}={{ step.url }} {% endfor %}"
        )

        self.assertEqual(out.strip(), "A=/a/ B=/b/")

    def test_a_step_missing_either_half_is_dropped_rather_than_drawn(self):
        # An account this server draws no page for has nowhere local to point;
        # an unnamed season has nothing to write. Neither is a step.
        out = render("{% crumbs '/a/' '' '' 'B' '/c/' 'C' as steps %}{{ steps|length }}")

        self.assertEqual(out, "1")

    def test_a_label_without_its_url_is_a_mistake_and_says_so(self):
        with self.assertRaises(TemplateSyntaxError):
            render("{% crumbs '/a/' 'A' '/b/' as steps %}")


USER = get_user_model()


def a_member(username):
    return USER.objects.create_user(username=username, password="pw-for-a-test")


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class TopLevelPagesHaveNoTrailTests(TestCase):
    """Pages reached by a search or a link, which sit under nothing."""

    NOTE_ID = "https://example.com/notes/11111111-2222-3333-4444-555555555555"

    @classmethod
    def setUpTestData(cls):
        cls.user = a_member("alice")
        profile = cls.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        cls.movie = Movie.objects.create(
            tmdb_id=98, title="Gladiator", overview="x", tmdb_poster_path=""
        )
        cls.show = TvShow.objects.create(tmdb_id=1399, title="Game of Thrones", overview="x")
        cls.person = Person.objects.create(tmdb_id=7467, name="David Fincher")
        cls.peer = FediRemoteActor.objects.create(
            id="https://peer.example/users/bob",
            username="bob",
            display_name="Bob",
            host="peer.example",
        )

    def assert_no_trail(self, url):
        response = self.client.get(url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(trail_of(response), [])
        self.assertNotContains(response, "app-breadcrumb")

    def test_a_film(self):
        self.assert_no_trail(reverse("movie_details", args=[self.movie.id]))

    def test_a_series(self):
        self.assert_no_trail(self.show.get_absolute_url())

    def test_a_person(self):
        self.assert_no_trail(reverse("person", args=[self.person.id]))

    def test_a_profile_here(self):
        self.assert_no_trail(f"/users/{self.user.username}")

    def test_a_profile_on_another_server(self):
        self.assert_no_trail(reverse("remote_profile", args=["peer.example", "bob"]))

    def test_a_post_written_here_about_a_film_held_here(self):
        movie_url = reverse("movie_details", args=[self.movie.id])
        FediActivity.objects.create(
            actor=self.user.fediactor,
            ap_id="https://example.com/activity/1",
            type="Create",
            visibility="public",
            payload={
                "id": "https://example.com/activity/1",
                "type": "Create",
                "actor": self.user.fediactor.actor_id,
                "object": {
                    "id": self.NOTE_ID,
                    "type": "Note",
                    "content": f'Watched <a href="https://example.com{movie_url}">it</a>',
                },
            },
        )

        self.assert_no_trail(reverse("note_object", args=[self.NOTE_ID.rsplit("/", 1)[-1]]))

    def test_a_post_from_another_server(self):
        row = FediRemoteActivity.objects.create(
            remote_actor=self.peer,
            ap_id="https://peer.example/act/1",
            type="Create",
            payload={
                "id": "https://peer.example/act/1",
                "type": "Create",
                "actor": self.peer.id,
                "object": {
                    "id": "https://peer.example/notes/1",
                    "type": "Note",
                    "content": "hello",
                    "attributedTo": self.peer.id,
                },
            },
        )

        self.assert_no_trail(reverse("remote_note", args=[row.id]))


class MovieTrailTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = a_member("ana")
        cls.movie = Movie.objects.create(
            tmdb_id=98, title="Gladiator", overview="x", tmdb_poster_path=""
        )
        cls.movie_url = reverse("movie_details", args=[cls.movie.id])

    def setUp(self):
        self.client.force_login(self.user)

    def test_a_form_opened_from_a_film_sits_under_the_film(self):
        response = self.client.get(reverse("add_to_watched", args=[self.movie.id]))

        self.assertEqual(
            trail_of(response), [("Gladiator", self.movie_url), ("Log this movie", None)]
        )

    def test_the_question_before_an_old_viewing_comes_off_sits_under_the_film(self):
        entry = Watched.objects.create(
            user=self.user, movie=self.movie, watched_date=timezone.now()
        )
        Watched.objects.filter(pk=entry.pk).update(
            ap_object_id="https://example.com/notes/old",
            created_at=timezone.now() - CORRECTION_WINDOW - datetime.timedelta(minutes=1),
        )

        response = self.client.get(reverse("retract_watched", args=[entry.id]))

        self.assertEqual(
            trail_of(response), [("Gladiator", self.movie_url), ("Remove from watched", None)]
        )

    def test_the_question_before_an_old_watchlist_entry_comes_off_sits_under_the_film(self):
        entry = Watchlist.objects.create(user=self.user, movie=self.movie)
        Watchlist.objects.filter(pk=entry.pk).update(
            ap_object_id="https://example.com/notes/wished",
            added_date=timezone.now() - CORRECTION_WINDOW - datetime.timedelta(minutes=1),
        )

        response = self.client.get(reverse("retract_watchlist", args=[self.movie.id]))

        self.assertEqual(
            trail_of(response),
            [("Gladiator", self.movie_url), ("Take it off your watchlist", None)],
        )


class TvTrailTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.show = TvShow.objects.create(
            tmdb_id=1399, title="Game of Thrones", overview="Nine noble families."
        )
        cls.season = TvSeason.objects.create(
            show=cls.show, season_number=1, name="Season 1", episode_count=1
        )
        cls.episode = TvEpisode.objects.create(
            season=cls.season,
            episode_number=1,
            name="Winter Is Coming",
            tmdb_episode_id=63056,
        )

    def test_a_season_sits_under_its_series(self):
        response = self.client.get(self.season.get_absolute_url())

        self.assertEqual(
            trail_of(response),
            [("Game of Thrones", self.show.get_absolute_url()), ("Season 1", None)],
        )

    def test_an_episode_sits_under_its_season_and_its_series(self):
        response = self.client.get(self.episode.get_absolute_url())

        self.assertEqual(
            trail_of(response),
            [
                ("Game of Thrones", self.show.get_absolute_url()),
                ("Season 1", self.season.get_absolute_url()),
                ("S01E01", None),
            ],
        )

    def test_the_show_and_season_are_not_drawn_twice_on_an_episode_page(self):
        response = self.client.get(self.episode.get_absolute_url())

        # Once in the trail, and nowhere else: the line under the heading that
        # used to repeat them was what a trail of one ancestor forced.
        self.assertEqual(response.content.decode().count("Game of Thrones</a>"), 1)

    def test_the_pages_carrying_a_trail_leak_no_template_markup(self):
        # A {# … #} comment holds for one line only; written across two it is
        # not a comment at all, and the second half is printed above the title.
        for url in (
            self.show.get_absolute_url(),
            self.season.get_absolute_url(),
            self.episode.get_absolute_url(),
        ):
            with self.subTest(url=url):
                self.assertNotIn("{#", self.client.get(url).content.decode())

    def test_a_form_opened_from_an_episode_keeps_the_whole_way_back(self):
        self.client.force_login(a_member("ana"))

        response = self.client.get(reverse("tv_log", args=["episode", self.episode.id]))

        self.assertEqual(
            [label for label, _ in trail_of(response)],
            ["Game of Thrones", "Season 1", "S01E01", "Log"],
        )

    def test_a_form_opened_from_a_series_names_it_as_its_page_does(self):
        show = TvShow.objects.create(
            tmdb_id=2, title="Stored name", translations={"en": {"title": "Kaamelott"}}
        )
        self.client.force_login(a_member("ana"))

        response = self.client.get(reverse("tv_log", args=["show", show.id]))

        self.assertEqual(
            trail_of(response), [("Kaamelott", show.get_absolute_url()), ("Log", None)]
        )

    def test_an_episodes_cast_and_crew_sit_under_the_episode(self):
        response = self.client.get(reverse("subject_credits", args=["episode", self.episode.id]))

        self.assertEqual(
            [label for label, _ in trail_of(response)],
            ["Game of Thrones", "Season 1", "S01E01", "Cast and crew"],
        )
        self.assertContains(response, "Cast and crew of Game of Thrones · Season 1 · S01E01")


class OwnedPagesTrailTests(TestCase):
    """A list, a page of the settings, a page of the administration."""

    @classmethod
    def setUpTestData(cls):
        cls.owner = a_member("alice")
        cls.root = a_superuser()

    def test_a_list_sits_under_its_owners_lists(self):
        lst = List.objects.create(owner=self.owner, title="Heists", visibility="public")
        owner_url = reverse("actor", args=["alice"])

        response = self.client.get(lst.get_absolute_url())

        self.assertEqual(
            trail_of(response),
            [("@alice", owner_url), ("Lists", owner_url + "?tab=lists"), ("Heists", None)],
        )

    def test_a_page_of_the_settings_sits_under_the_settings(self):
        self.client.force_login(self.owner)

        response = self.client.get(reverse("data_export"))

        self.assertEqual(trail_of(response)[0], ("Settings", reverse("settings")))
        self.assertEqual(len(trail_of(response)), 2)

    def test_an_account_in_the_administration_sits_under_its_accounts(self):
        self.client.force_login(self.root)

        response = self.client.get(reverse("moderation_local_account", args=["alice"]))

        self.assertEqual(
            [label for label, _ in trail_of(response)], ["Administration", "Accounts", "alice"]
        )
