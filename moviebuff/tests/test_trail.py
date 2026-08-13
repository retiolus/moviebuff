"""Where a page says it is, and whether the way back can be walked.

Every trail on the site used to stop after one ancestor, which made two faults
that read as one: a page named a step it could not have been reached through
(an episode under a season, with no show anywhere), and the pages worked around
it by drawing the missing steps again in their own content, a few pixels below.

These tests read the trail off the rendered page rather than the context, since
a step that is not a link is the fault being guarded against and only the markup
shows it.
"""

from html.parser import HTMLParser

from django.contrib.auth import get_user_model
from django.template import Context, Template, TemplateSyntaxError
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from fedi.models import FediActivity
from movies.models import Movie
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
    def test_arguments_are_read_as_a_url_and_a_label_per_ancestor(self):
        out = render(
            "{% crumbs '/a/' 'A' '/b/' 'B' as steps %}"
            "{% for step in steps %}{{ step.label }}={{ step.url }} {% endfor %}"
        )

        self.assertEqual(out.strip(), "A=/a/ B=/b/")

    def test_a_step_missing_either_half_is_dropped_rather_than_drawn(self):
        # A note about a title this server does not hold has nowhere local to
        # point; an unnamed season has nothing to write. Neither is a step.
        out = render("{% crumbs '/a/' '' '' 'B' '/c/' 'C' as steps %}{{ steps|length }}")

        self.assertEqual(out, "1")

    def test_a_label_without_its_url_is_a_mistake_and_says_so(self):
        with self.assertRaises(TemplateSyntaxError):
            render("{% crumbs '/a/' 'A' '/b/' as steps %}")


class MovieTrailTests(TestCase):
    def setUp(self):
        self.movie = Movie.objects.create(
            tmdb_id=98, title="Gladiator", overview="x", tmdb_poster_path=""
        )

    def test_a_film_hangs_off_the_one_search(self):
        response = self.client.get(reverse("movie_details", args=[self.movie.id]))

        self.assertEqual(
            trail_of(response), [("Search", reverse("search")), ("Gladiator", None)]
        )

    def test_a_form_opened_from_a_film_keeps_the_film_and_what_is_above_it(self):
        get_user_model().objects.create_user(username="ana", password="pw-for-a-test")
        self.client.login(username="ana", password="pw-for-a-test")

        response = self.client.get(reverse("add_to_watched", args=[self.movie.id]))

        self.assertEqual(
            trail_of(response),
            [
                ("Search", reverse("search")),
                ("Gladiator", reverse("movie_details", args=[self.movie.id])),
                ("Log this movie", None),
            ],
        )


class TvTrailTests(TestCase):
    def setUp(self):
        self.show = TvShow.objects.create(
            tmdb_id=1399, title="Game of Thrones", overview="Nine noble families."
        )
        self.season = TvSeason.objects.create(
            show=self.show, season_number=1, name="Season 1", episode_count=1
        )
        self.episode = TvEpisode.objects.create(
            season=self.season,
            episode_number=1,
            name="Winter Is Coming",
            tmdb_episode_id=63056,
        )

    def test_a_show_hangs_off_the_search_the_way_a_film_does(self):
        response = self.client.get(self.show.get_absolute_url())

        self.assertEqual(
            trail_of(response),
            [("Search", reverse("search")), ("Game of Thrones", None)],
        )

    def test_a_season_names_the_show_it_belongs_to(self):
        response = self.client.get(self.season.get_absolute_url())

        self.assertEqual(
            trail_of(response),
            [
                ("Search", reverse("search")),
                ("Game of Thrones", self.show.get_absolute_url()),
                ("Season 1", None),
            ],
        )

    def test_an_episode_names_both_its_season_and_its_show(self):
        # The whole fault in one page: the trail said "Season 1 › S1E1" and
        # nothing on it could tell you which series that was.
        response = self.client.get(self.episode.get_absolute_url())

        self.assertEqual(
            trail_of(response),
            [
                ("Search", reverse("search")),
                ("Game of Thrones", self.show.get_absolute_url()),
                ("Season 1", self.season.get_absolute_url()),
                ("S1E1", None),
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
        get_user_model().objects.create_user(username="ana", password="pw-for-a-test")
        self.client.login(username="ana", password="pw-for-a-test")

        response = self.client.get(reverse("tv_log", args=["episode", self.episode.id]))

        self.assertEqual(
            [label for label, _ in trail_of(response)],
            ["Search", "Game of Thrones", "Season 1", "S1E1", "Log"],
        )


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class PermalinkTrailTests(TestCase):
    """A note about a film: the film is a step, and the note is where you are."""

    NOTE_ID = "https://example.com/notes/11111111-2222-3333-4444-555555555555"

    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="alice", password="pw-for-a-test"
        )
        profile = self.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        self.movie = Movie.objects.create(
            tmdb_id=98, title="Gladiator", overview="x", tmdb_poster_path=""
        )
        self.movie_url = reverse("movie_details", args=[self.movie.id])

    def a_note(self, content):
        FediActivity.objects.create(
            actor=self.user.fediactor,
            ap_id="https://example.com/activity/1",
            type="Create",
            visibility="public",
            payload={
                "id": "https://example.com/activity/1",
                "type": "Create",
                "actor": self.user.fediactor.actor_id,
                "object": {"id": self.NOTE_ID, "type": "Note", "content": content},
            },
        )
        return self.client.get(
            reverse("note_object", args=[self.NOTE_ID.rsplit("/", 1)[-1]])
        )

    def test_the_film_a_note_is_about_is_a_step_and_not_the_end(self):
        # It used to end the trail, which is the one place a name is not a
        # link: the page named a film we hold and would not open it.
        response = self.a_note(f'Watched <a href="https://example.com{self.movie_url}">it</a>')

        self.assertEqual(
            trail_of(response),
            [
                ("@alice", reverse("actor", args=["alice"])),
                ("Gladiator", self.movie_url),
                ("Activity", None),
            ],
        )

    def test_a_film_this_server_does_not_hold_is_left_out_of_the_trail(self):
        # There is no local page to step through, and a trail that walks off
        # the site is worse than one that stops early.
        response = self.a_note("Watched something on another server.")

        self.assertEqual(
            trail_of(response),
            [("@alice", reverse("actor", args=["alice"])), ("Activity", None)],
        )
