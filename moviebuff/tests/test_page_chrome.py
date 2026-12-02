"""What every page owes its reader, said once and only once."""

import re
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from fedi.audience import PUBLIC_AUDIENCE
from fedi.models import FediRemoteActor, FediRemoteList
from lists.models import List, ListEntry
from movies.models import Movie, Watched, Watchlist
from tv.models import TvEpisode, TvSeason, TvShow

H1 = re.compile(r"<h1[^>]*>(.*?)</h1>", re.DOTALL | re.IGNORECASE)
TITLE = re.compile(r"<title>(.*?)</title>", re.DOTALL)
NAVBAR = re.compile(r'<nav class="[^"]*app-navbar[^"]*".*?</nav>', re.DOTALL)
NAV_ACTIVE = re.compile(r'<a class="nav-link active"[^>]*>(.*?)</a>', re.DOTALL)
TEMPLATE = re.compile(r'<template id="tab-strip-arrows">(.*?)</template>', re.DOTALL)
BUTTON = re.compile(r"<button[^>]*>")
LABEL = re.compile(r'aria-label="([^"]*)"')


def words(html: str) -> str:
    return " ".join(re.sub(r"<[^>]+>", " ", html).split())


def bar_entry_being_read(html: str) -> set[str]:
    """Return the lit entries of the bar at the top, not of a strip inside a page."""
    bar = NAVBAR.search(html)
    return {words(label) for label in NAV_ACTIVE.findall(bar.group(0) if bar else "")}


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class EveryPageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(
            username="alice", password="pwd", email="a@example.com"
        )
        movie = Movie.objects.create(
            title="Ponyo",
            overview="",
            release_date="2008-07-19",
            tmdb_poster_path="/p.jpg",
        )
        Watchlist.objects.create(user=cls.user, movie=movie)
        Watched.objects.create(user=cls.user, movie=movie, watched_date=timezone.now())
        cls.list = List.objects.create(title="Christmas", owner=cls.user)
        ListEntry.objects.create(list=cls.list, movie=movie, added_by=cls.user)

    def pages(self):
        # "/" redirects a member, so it is a guest page: checked on its own below.
        return [
            reverse("login"),
            reverse("register"),
            reverse("local_timeline"),
            reverse("subscribed_timeline"),
            reverse("network_timeline"),
            reverse("search"),
            reverse("actor", args=["alice"]),
            reverse("actor", args=["alice"]) + "?tab=watched",
            reverse("actor", args=["alice"]) + "?tab=watchlist",
            reverse("actor", args=["alice"]) + "?tab=lists",
            reverse("actor", args=["alice"]) + "?tab=calendar",
            reverse("actor", args=["alice"]) + "?tab=calendar&view=agenda",
            reverse("followers", args=["alice"]),
            reverse("following", args=["alice"]),
            reverse("settings"),
            reverse("password_change"),
            reverse("list_detail", args=[self.list.id]),
            reverse("list_edit", args=[self.list.id]),
            reverse("list_share", args=[self.list.id]),
        ]

    def test_every_page_has_exactly_one_first_level_heading(self):
        self.client.force_login(self.user)
        for path in self.pages():
            with self.subTest(path=path):
                body = self.client.get(path).content.decode()
                self.assertEqual(len(H1.findall(body)), 1, f"{path} has the wrong count")

    def test_every_tab_carries_the_name_of_the_site_but_the_landing_page(self):
        self.client.force_login(self.user)
        for path in self.pages():
            with self.subTest(path=path):
                title = words(TITLE.search(self.client.get(path).content.decode()).group(1))
                self.assertTrue(title, f"{path} has an empty title")
                self.assertTrue(title.endswith("· MovieBuff"), f"{path} titled {title!r}")

    def test_no_page_opens_by_repeating_the_bar_entry_that_leads_to_it(self):
        self.client.force_login(self.user)
        for path in self.pages():
            with self.subTest(path=path):
                body = self.client.get(path).content.decode()
                heading = words(H1.search(body).group(1))
                self.assertNotIn(
                    heading,
                    bar_entry_being_read(body),
                    f"{path} says {heading!r} twice",
                )

    def test_a_page_whose_tabs_open_in_place_marks_its_strip_and_panel_once(self):
        # js/touch_navigation.js swaps #tab-panel and its strip: two of either would swap the wrong
        # one.
        self.client.force_login(self.user)
        in_place = [
            reverse("local_timeline"),
            reverse("subscribed_timeline"),
            reverse("network_timeline"),
            reverse("actor", args=["alice"]),
            reverse("actor", args=["alice"]) + "?tab=calendar",
            reverse("followers", args=["alice"]),
            reverse("following", args=["alice"]),
            reverse("notifications"),
            reverse("notifications") + "?kind=mention",
            reverse("settings"),
            reverse("settings") + "?tab=notifications",
        ]
        for path in in_place:
            with self.subTest(path=path):
                body = self.client.get(path).content.decode()
                self.assertEqual(body.count('id="tab-strip"'), 1)
                self.assertEqual(body.count('id="tab-panel"'), 1)
                self.assertLess(body.index('id="tab-strip"'), body.index('id="tab-panel"'))

    def test_every_strip_of_tabs_is_handed_named_arrows_out_of_the_tab_order(self):
        # js/tab_strip.js frames every `.app-tabs` and clones these beside it, hidden until it has
        # measured.
        for language, names in (
            ("en", ["Previous tabs", "Next tabs"]),
            ("fr", ["Onglets précédents", "Onglets suivants"]),
        ):
            with self.subTest(language=language):
                body = self.client.get(
                    reverse("actor", args=["alice"]), HTTP_ACCEPT_LANGUAGE=language
                ).content.decode()
                self.assertIn('class="nav app-tabs', body)
                self.assertEqual(body.count('<template id="tab-strip-arrows">'), 1)
                arrows = BUTTON.findall(TEMPLATE.search(body).group(1))
                self.assertEqual([LABEL.search(arrow).group(1) for arrow in arrows], names)
                for arrow in arrows:
                    self.assertIn('tabindex="-1"', arrow)
                    self.assertRegex(arrow, r"\shidden\b")

    def test_an_account_elsewhere_has_a_panel_only_where_it_has_tabs(self):
        self.client.force_login(self.user)
        FediRemoteActor.objects.create(
            id="https://catalogue.example/users/bob",
            username="bob",
            host="catalogue.example",
            is_catalogue=True,
            last_synced_at=timezone.now(),
        )
        FediRemoteActor.objects.create(
            id="https://mamot.example/users/carol", username="carol", host="mamot.example"
        )
        with patch("fedi.views.sync_is_due", return_value=False):
            shelves = self.client.get(reverse("remote_profile", args=["catalogue.example", "bob"]))
            words_only = self.client.get(reverse("remote_profile", args=["mamot.example", "carol"]))
        for response, panels in ((shelves, 1), (words_only, 0)):
            with self.subTest(path=response.request["PATH_INFO"]):
                body = response.content.decode()
                self.assertEqual(body.count('id="tab-panel"'), panels)
                self.assertEqual(body.count("<div"), body.count("</div>"))

    def test_a_page_about_one_thing_offers_its_own_address_to_copy_or_share(self):
        # The installed app has no address bar: js/post_menu.js copies or shares what these carry.
        show = TvShow.objects.create(title="Severance")
        season = TvSeason.objects.create(show=show, season_number=1)
        episode = TvEpisode.objects.create(season=season, episode_number=1)
        get_user_model().objects.create_user(username="bob")
        peer = FediRemoteActor.objects.create(
            id="https://peer.example/users/carol", username="carol", host="peer.example"
        )
        kept = FediRemoteList.objects.create(
            remote_actor=peer,
            note_id="https://peer.example/notes/1",
            list_id="https://peer.example/lists/1",
            href="https://peer.example/lists/1",
            name="Noir",
            audience=PUBLIC_AUDIENCE,
            published=timezone.now(),
            updated=timezone.now(),
        )
        movie = Movie.objects.get().get_absolute_url()
        alice = reverse("actor", args=["alice"])
        # Alice's own page, then the menu of an account the reader may act on, here and elsewhere.
        member = [
            alice,
            reverse("actor", args=["bob"]),
            reverse("remote_profile", args=["peer.example", "carol"]),
            movie,
            show.get_absolute_url(),
            season.get_absolute_url(),
            episode.get_absolute_url(),
            self.list.get_absolute_url(),
            kept.get_absolute_url(),
        ]
        # A visitor may act on no account: the page has a menu of its own.
        for reader, paths in ((self.user, member), (None, [alice, movie])):
            if reader:
                self.client.force_login(reader)
            else:
                self.client.logout()
            for path in paths:
                with (
                    self.subTest(path=path, member=bool(reader)),
                    patch("movies.views.refresh_movie"),
                    patch("tv.views.ensure_show"),
                    patch("tv.views.ensure_season", return_value=None),
                    patch("fedi.views.sync_is_due", return_value=False),
                ):
                    body = self.client.get(path).content.decode()
                    self.assertEqual(body.count(f'data-copy-link="{path}"'), 1)
                    self.assertEqual(body.count(f'data-share-link="{path}"'), 1)

    def test_the_landing_page_is_whole_for_the_guest_it_is_written_for(self):
        body = self.client.get(reverse("home")).content.decode()
        self.assertEqual(len(H1.findall(body)), 1)
        self.assertEqual(words(TITLE.search(body).group(1)), "MovieBuff")

    def test_the_site_names_itself_once_in_the_chrome(self):
        self.client.force_login(self.user)
        body = self.client.get(reverse("actor", args=["alice"])).content.decode()
        # Once in the bar, once in the licence line at the foot.
        shown = re.sub(r"<head>.*?</head>", "", body, flags=re.DOTALL)
        shown = re.sub(r'<div class="pwa-offer".*?</div>\s*</div>', "", shown, flags=re.DOTALL)
        self.assertEqual(shown.count(">MovieBuff<"), 1)


class TemplateCommentTests(SimpleTestCase):
    """A comment must not end up on the page it explains.

    Django's lexer matches `{# ... #}` without DOTALL: across two lines it is printed word for word.
    """

    COMMENT_OPENS = re.compile(r"\{#(?![^\n]*#\})")

    def test_no_template_carries_a_comment_that_spans_a_line(self):
        root = Path(__file__).resolve().parent.parent.parent
        templates = [
            path
            for pattern in ("*/templates/**/*.html", "*/*/templates/**/*.html")
            for path in root.glob(pattern)
        ]
        self.assertTrue(templates, "no templates found to check")
        for path in templates:
            with self.subTest(template=str(path.relative_to(root))):
                offending = self.COMMENT_OPENS.findall(path.read_text())
                self.assertEqual(
                    offending,
                    [],
                    "use {% comment %} for a comment longer than one line",
                )
