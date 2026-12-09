"""Sensitive titles: the kinds TMDB files them under, and how each reader meets them."""

import datetime
from importlib import import_module
from io import StringIO
from unittest.mock import Mock, patch

import requests
from django.apps import apps
from django.contrib.auth.models import AnonymousUser
from django.core.cache import cache
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from connectors.tmdb_connector import TmdbUnavailable
from fedi.models import FediActivity
from fedi.services.topic import spread_to_answers
from imports.matching import Matcher
from imports.sources import Entry
from moderation.models import ModerationAction
from moviebuff.catalogue_search import find_here
from moviebuff.catalogues import MOVIE
from moviebuff.sensitive import categories_in
from moviebuff.sensitive_titles import treatments_for
from moviebuff.welcome import invitation_posters
from moviebuff.year_facts import revive
from movies.models import CatalogueSettings, Movie, Watched
from movies.services import refresh_movie
from movies.tests.factories import logged, shelved
from notifications.tests.harness import PUBLIC, a_member
from people.models import Person
from tv.models import TvShow, TvWatch, TvWatchlist
from tv.services.catalogue import ensure_show

NOW = timezone.now()
ECCHI = {"keywords": {"results": [{"id": 1, "name": "Ecchi"}]}}
HENTAI = {"keywords": {"keywords": [{"id": 2, "name": "hentai"}]}}
PORN, EROTICA = ["pornography"], ["erotica"]


def a_film(tmdb_id, title, kinds):
    return Movie.objects.create(
        tmdb_id=tmdb_id,
        title=title,
        overview="",
        tmdb_poster_path="/p.jpg",
        sensitive_categories=kinds,
    )


def the_server(**treatments):
    CatalogueSettings.objects.update_or_create(pk=1, defaults={"sensitive_titles": treatments})


class ReadingTheAnswerTests(SimpleTestCase):
    def test_what_an_answer_says(self):
        for payload, kinds in (
            ({"adult": True}, PORN),
            ({"adult": False}, None),
            ({"adult": True, "keywords": {"keywords": [{"name": "softcore"}]}}, PORN + EROTICA),
            ({"adult": False, "keywords": {"keywords": [{"name": "Hentai"}]}}, ["hentai"]),
            ({**HENTAI, "genres": [{"id": 16, "name": "Animation"}]}, ["hentai"]),
            ({**HENTAI, "genres": [{"id": 18, "name": "Drama"}]}, []),
            (
                {
                    "keywords": {"results": [{"name": "hentai"}, {"name": "anime"}]},
                    "genres": [{"id": 18, "name": "Drama"}],
                },
                ["hentai"],
            ),
            (ECCHI, ["ecchi"]),
            ({"keywords": {"keywords": [{"name": "heist"}]}}, []),
            ({"title": "Nothing said"}, None),
        ):
            with self.subTest(payload=payload):
                self.assertEqual(categories_in(payload), kinds)


class FiledBeforeTests(TestCase):
    def test_a_title_tagged_hentai_outside_animation_loses_the_kind(self):
        films = {
            "live": a_film(1, "Demonlover", ["hentai"]),
            "anime": a_film(2, "Belladonna of Sadness", ["hentai"]),
            "unread": a_film(3, "Not read yet", ["hentai"]),
        }
        Movie.objects.filter(pk=films["live"].pk).update(genres=["Drama", "Thriller"])
        Movie.objects.filter(pk=films["anime"].pk).update(genres=["Animation", "Drama"])
        shows = {
            key: TvShow.objects.create(
                tmdb_id=tmdb_id,
                title="Show",
                genres=genres,
                is_anime=key == "anime",
                sensitive_categories=["hentai", "ecchi"],
            )
            for tmdb_id, key, genres in (
                (4, "live", ["Drama"]),
                (5, "animated", ["Animation"]),
                (6, "unread", []),
                (7, "anime", ["Comedy"]),
            )
        }

        for name in (
            "movies.migrations.0053_hentai_only_animated",
            "tv.migrations.0049_hentai_only_animated",
        ):
            import_module(name).forwards(apps, None)

        kept = {
            key: Movie.objects.get(pk=film.pk).sensitive_categories for key, film in films.items()
        }
        self.assertEqual(kept, {"live": [], "anime": ["hentai"], "unread": ["hentai"]})
        kept = {
            key: TvShow.objects.get(pk=show.pk).sensitive_categories for key, show in shows.items()
        }
        both = ["hentai", "ecchi"]
        self.assertEqual(kept, {"live": ["ecchi"], "animated": both, "unread": both, "anime": both})


class KeptFromTmdbTests(TestCase):
    def test_a_film_keeps_what_its_keywords_say(self):
        movie = Movie.objects.create(tmdb_id=1, title="", overview="", tmdb_poster_path="")
        connector = Mock()
        connector.get_movie_details.return_value = {
            "title": "Film",
            "adult": False,
            "keywords": {"keywords": [{"name": "erotica"}]},
        }

        refresh_movie(movie, connector=connector)

        movie.refresh_from_db()
        self.assertEqual(movie.sensitive_categories, EROTICA)
        self.assertIn("keywords", connector.get_movie_details.call_args.kwargs["append"])

    def test_a_series_keeps_what_its_keywords_say(self):
        connector = Mock()
        connector.get_tv_details.return_value = {"name": "Show", "seasons": [], **ECCHI}

        self.assertEqual(ensure_show(7, connector=connector).sensitive_categories, ["ecchi"])

    def test_an_answer_that_says_nothing_leaves_the_title_unasked(self):
        connector = Mock()
        connector.get_tv_details.return_value = {"name": "Show", "seasons": []}

        self.assertIsNone(ensure_show(7, connector=connector).sensitive_categories)


def gone():
    """What TMDB answers for a title it no longer has."""
    response = requests.Response()
    response.status_code = 404
    return requests.HTTPError("TMDB: HTTP 404", response=response)


class BackfillTests(TestCase):
    def run_command(self, connector, **opts):
        out, err = StringIO(), StringIO()
        with patch(
            "moviebuff.management.commands.backfill_catalogue.TMDbConnector",
            return_value=connector,
        ) as built:
            call_command("backfill_catalogue", stdout=out, stderr=err, **opts)
        self.assertIs(built.call_args.kwargs["raises_unavailable"], True)
        return out.getvalue(), err.getvalue()

    def a_connector(self):
        connector = Mock()
        connector.get_movie_details.return_value = {"adult": False, "keywords": {"keywords": []}}
        connector.get_tv_details.return_value = ECCHI
        return connector

    def a_title(self, tmdb_id, **fields):
        return Movie.objects.create(
            tmdb_id=tmdb_id, title=f"Film {tmdb_id}", overview="", tmdb_poster_path="", **fields
        )

    def test_what_members_keep_is_read_whole_and_the_rest_only_sorted(self):
        movie = self.a_title(1)
        never_read = self.a_title(4, sensitive_categories=[])
        known = self.a_title(3, sensitive_categories=[], last_updated=1)
        nobody_keeps = self.a_title(7, sensitive_categories=[])
        show = TvShow.objects.create(tmdb_id=2, title="Show")
        sorted_without_length = TvShow.objects.create(
            tmdb_id=5, title="Long", sensitive_categories=[]
        )
        member = a_member("keeper")
        Watched.objects.create(user=member, movie=never_read, watched_precision="unknown")
        TvWatch.objects.create(user=member, show=sorted_without_length, watched_precision="unknown")
        read_today = TvShow.objects.create(tmdb_id=6, title="Read today")
        a_day_ago = timezone.now() - datetime.timedelta(days=2)
        TvShow.objects.filter(tmdb_id__in=[2, 5]).update(updated_at=a_day_ago)
        connector = self.a_connector()
        connector.get_movie_details.return_value = {
            "adult": False,
            "runtime": 101,
            "keywords": {"keywords": []},
        }
        connector.get_tv_details.return_value = {**ECCHI, "last_episode_to_air": {"runtime": 24}}

        self.run_command(connector)

        for row in (movie, never_read, show, sorted_without_length, read_today):
            row.refresh_from_db()
        self.assertEqual((movie.sensitive_categories, never_read.runtime), ([], "101"))
        self.assertEqual(
            (show.sensitive_categories, sorted_without_length.episode_runtime), (["ecchi"], 24)
        )
        self.assertIsNone(read_today.sensitive_categories)
        asked = [call.args[0] for call in connector.get_movie_details.call_args_list]
        self.assertEqual(sorted(asked), [movie.tmdb_id, never_read.tmdb_id])
        self.assertNotIn(nobody_keeps.tmdb_id, asked)
        self.assertNotIn(known.tmdb_id, asked)

    def test_a_title_tmdb_no_longer_has_is_sorted_and_one_it_cannot_answer_for_left(self):
        for error, kinds, said in (
            (TmdbUnavailable("HTTP 503"), None, "movie 1: no answer from TMDB (HTTP 503)"),
            (gone(), [], "movie 1: TMDB no longer has it"),
        ):
            with self.subTest(said=said):
                Movie.objects.all().delete()
                movie = self.a_title(1)
                connector = self.a_connector()
                connector.get_movie_details.side_effect = error

                out, err = self.run_command(connector)

                self.assertEqual(Movie.objects.get(pk=movie.pk).sensitive_categories, kinds)
                self.assertIn(said, out + err)

    def test_a_limit_counts_titles_read_past_those_tmdb_will_not_answer_for(self):
        for tmdb_id in range(1, 5):
            self.a_title(tmdb_id)
        connector = self.a_connector()
        connector.get_movie_details.side_effect = [TmdbUnavailable("HTTP 503"), gone(), {}, {}]

        self.run_command(connector, limit=2)

        self.assertEqual(connector.get_movie_details.call_count, 4)
        connector.get_tv_details.assert_not_called()

    def test_a_tmdb_that_stops_answering_stops_the_run_but_titles_it_no_longer_has_do_not(self):
        for tmdb_id in range(1, 26):
            self.a_title(tmdb_id)
        for error, asked in ((TmdbUnavailable("ReadTimeout"), 20), (gone(), 25)):
            with self.subTest(error=error):
                connector = self.a_connector()
                connector.get_movie_details.side_effect = error

                self.run_command(connector)

                self.assertEqual(connector.get_movie_details.call_count, asked)

    def test_the_run_says_how_far_it_is(self):
        for tmdb_id in range(1, 4):
            self.a_title(tmdb_id)

        with patch("moviebuff.management.commands.backfill_catalogue.PROGRESS_EVERY", 2):
            out, _err = self.run_command(self.a_connector())

        self.assertIn("2/3 titles", out)


class WhoMeetsWhatTests(TestCase):
    def test_the_server_decides_and_a_member_changes_only_what_it_does_not_hide(self):
        member = a_member("member", sensitive_titles={"pornography": "shown", "erotica": "shown"})
        self.assertEqual(treatments_for(AnonymousUser())["erotica"], "warning")
        for server, member_meets in (
            ({}, {"pornography": "hidden", "erotica": "shown", "ecchi": "warning"}),
            ({"pornography": "warning"}, {"pornography": "shown"}),
            ({"erotica": "hidden"}, {"erotica": "hidden"}),
        ):
            with self.subTest(server=server):
                the_server(**server)
                meets = treatments_for(type(member).objects.get(pk=member.pk))
                self.assertEqual({kind: meets[kind] for kind in member_meets}, member_meets)


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class MeetingThemTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.author = a_member("author")
        cls.reader = a_member("reader")
        cls.chose = a_member("chose", sensitive_titles={"erotica": "shown"})
        # Of two kinds, the stricter decides.
        cls.porn = a_film(1, "Hidden Film", PORN + EROTICA)
        cls.erotica = a_film(2, "Warned Film", EROTICA)
        cls.plain = a_film(3, "Plain Film", [])
        for movie in (cls.porn, cls.erotica, cls.plain):
            logged(cls.author, movie, watched_date=NOW, watched_precision="day", rating=4.0)

    def setUp(self):
        cache.clear()

    def page(self, viewer, url):
        self.client.force_login(viewer) if viewer else self.client.logout()
        return self.client.get(url)

    def test_a_hidden_title_opens_only_for_whoever_keeps_an_entry_on_it(self):
        url = reverse("movie_details", args=[self.porn.pk])
        for viewer, status in ((None, 404), (self.reader, 404), (self.author, 200)):
            with self.subTest(viewer=viewer):
                self.assertEqual(self.page(viewer, url).status_code, status)
        hidden = self.page(self.reader, url)
        self.assertContains(hidden, "Pornography", status_code=404)
        self.assertNotContains(hidden, "Hidden Film", status_code=404)
        self.assertNotContains(hidden, "sensitive-titles", status_code=404)

    def test_a_warned_title_is_blurred_until_the_member_says_otherwise(self):
        url = reverse("movie_details", args=[self.erotica.pk])
        for viewer, warned in ((None, True), (self.reader, True), (self.chose, False)):
            with self.subTest(viewer=viewer):
                body = self.page(viewer, url).content.decode()
                self.assertIn("Warned Film", body)
                self.assertIs("poster-warned" in body, warned)

    def test_adding_one_is_refused_and_taking_one_back_is_not(self):
        self.client.force_login(self.reader)
        added = self.client.post(reverse("add_watchlist", args=[self.porn.pk]))
        self.assertEqual(added.status_code, 404)

        self.client.force_login(self.author)
        shelved(self.author, self.porn)
        self.client.post(reverse("remove_watchlist", args=[self.porn.pk]))
        self.assertFalse(self.author.watchlist_set.live().exists())

    def test_others_meet_the_entries_as_they_meet_the_titles(self):
        # A boost names the note it passes on and no title: it must not unveil it.
        note = Watched.objects.get(movie=self.erotica).activity
        FediActivity.objects.create(
            actor=self.reader.fediactor,
            ap_id="https://example.com/activities/boost",
            type="Announce",
            payload={"type": "Announce", "object": note.object_id},
        )
        for viewer, hidden_shown, warned in (
            (self.reader, False, True),
            (self.chose, False, False),
            (self.author, True, False),
        ):
            for tab in ("watched", "activity"):
                with self.subTest(viewer=viewer, tab=tab):
                    body = self.page(viewer, reverse("actor", args=["author"]) + f"?tab={tab}")
                    self.assertContains(body, "Warned Film")
                    self.assertIs("Hidden Film" in body.content.decode(), hidden_shown)
                    self.assertIs("poster-warning" in body.content.decode(), warned)

    def test_a_public_feed_never_shows_what_never_goes_out_public(self):
        the_server(pornography="warning")
        member = a_member("member", sensitive_titles={"pornography": "shown"})
        # As a note sent before TMDB flagged its title.
        FediActivity.objects.filter(movie=self.porn).update(visibility="public")

        body = self.page(member, reverse("local_timeline")).content.decode()

        self.assertIn("Warned Film", body)
        self.assertNotIn("Hidden Film", body)

    def test_an_answer_is_kept_as_what_it_answers(self):
        note = Watched.objects.get(movie=self.porn).activity
        answer = FediActivity.objects.create(
            actor=self.reader.fediactor,
            ap_id="https://example.com/activities/answer",
            type="Create",
            payload={
                "object": {
                    "type": "Note",
                    "id": "https://example.com/notes/answer",
                    "inReplyTo": note.object_id,
                    "content": "Hm.",
                }
            },
        )

        self.assertEqual(answer.movie, self.porn)

        # An answer held before what it answers is filed once that arrives.
        early = FediActivity.objects.create(
            actor=self.reader.fediactor,
            ap_id="https://example.com/activities/early",
            type="Create",
            payload={
                "object": {
                    "type": "Note",
                    "id": "https://example.com/notes/early",
                    "inReplyTo": "https://peer.example/notes/1",
                    "content": "First!",
                }
            },
        )
        self.assertIsNone(early.movie)
        spread_to_answers("https://peer.example/notes/1", movie_id=self.porn.pk)
        early.refresh_from_db()
        self.assertEqual(early.movie, self.porn)

    def test_a_search_of_what_is_held_leaves_out_the_hidden_kinds(self):
        for hidden, found in (([], 3), (["pornography"], 2), (["pornography", "erotica"], 1)):
            with self.subTest(hidden=hidden):
                self.assertEqual(len(find_here("Film", "movie", hidden=hidden).hits), found)

    def test_a_member_chooses_only_what_the_server_does_not_hide(self):
        self.client.force_login(self.reader)
        page = self.page(self.reader, reverse("settings")).content.decode()
        self.assertIn('name="sensitive_erotica"', page)
        self.assertNotIn('name="sensitive_pornography"', page)

        self.client.post(
            reverse("settings"),
            {"tab": "account", "sensitive_erotica": "shown", "sensitive_ecchi": "warning"},
        )

        self.reader.userprofile.refresh_from_db()
        self.assertEqual(self.reader.userprofile.sensitive_titles, {"erotica": "shown"})

    def test_the_moderators_choice_is_logged_when_it_changes(self):
        staff = a_member("staff")
        staff.is_superuser = True
        staff.save()
        self.client.force_login(staff)
        defaults = {"pornography": "hidden", "erotica": "warning", "hentai": "hidden"}
        for sent, logged_changes in (
            ({**defaults, "ecchi": "shown"}, 1),
            ({**defaults, "ecchi": "shown"}, 1),
        ):
            self.client.post(reverse("moderation_settings"), {"form": "titles", **sent})
            self.assertEqual(ModerationAction.objects.count(), logged_changes)
        line = ModerationAction.objects.get()
        self.assertEqual(line.kind, ModerationAction.Kind.SENSITIVE_TITLES_CHANGED)
        self.assertEqual(line.data, {"ecchi": ["warning", "shown"]})

        self.client.force_login(self.reader)
        refused = self.client.post(reverse("moderation_settings"), {"form": "titles"})
        self.assertEqual(refused.status_code, 404)

    def test_what_leaves_for_other_servers_is_sensitive_and_never_public_if_explicit(self):
        for movie, sensitive, public in (
            (self.porn, True, False),
            (self.erotica, True, True),
            (self.plain, False, True),
        ):
            note = Watched.objects.get(movie=movie).activity.payload
            with self.subTest(movie=movie.title):
                self.assertIs(note["object"].get("sensitive", False), sensitive)
                self.assertIs(PUBLIC in note["to"], public)
        line = shelved(self.author, self.porn)
        note = FediActivity.objects.get(object_id=line.ap_object_id).payload
        self.assertIs(note["object"]["sensitive"], True)
        self.assertNotIn(PUBLIC, note["to"])

    def test_a_series_is_kept_and_sent_as_a_film_is(self):
        show = TvShow.objects.create(tmdb_id=9, title="Hidden Series", sensitive_categories=PORN)
        added = reverse("tv_watchlist_add", args=["show", show.pk])
        self.client.force_login(self.reader)
        self.assertEqual(self.client.post(added).status_code, 404)
        the_server(pornography="warning")
        self.assertEqual(self.page(None, show.get_absolute_url()).status_code, 200)
        self.client.force_login(self.reader)
        self.client.post(added)

        note = TvWatchlist.objects.get(user=self.reader, show=show).activity.payload
        self.assertIs(note["object"]["sensitive"], True)
        self.assertNotIn(PUBLIC, note["to"])
        the_server()
        self.assertEqual(self.page(self.chose, show.get_absolute_url()).status_code, 404)

    def test_an_import_leaves_a_hidden_kind_unplaced(self):
        for hidden, placed in ((["pornography"], None), ([], self.porn)):
            with self.subTest(hidden=hidden):
                match = Matcher(connector=Mock(), hidden=hidden).match(
                    Entry(source_ref="x", kind=MOVIE, title="Hidden", ids={"tmdb": "1"})
                )
                self.assertEqual(match.movie, placed)

    def test_a_persons_page_lists_one_only_for_who_may_see_it(self):
        person = Person.objects.create(tmdb_id=5, name="Someone")
        # Held here as hentai, which TMDB's credits do not say.
        a_film(4, "Drawn Film", ["hentai"])
        works = [
            {"media_type": "movie", "id": 1, "title": "Hidden Film", "adult": True},
            {"media_type": "movie", "id": 3, "title": "Plain Film", "adult": False},
            {"media_type": "movie", "id": 4, "title": "Drawn Film", "adult": False},
        ]
        connector = Mock()
        connector.return_value.get_person.return_value = {
            "name": "Someone",
            "combined_credits": {"cast": works, "crew": []},
        }
        with patch("people.filmography.TMDbConnector", connector):
            for server, shown in (({}, False), ({"pornography": "shown", "hentai": "shown"}, True)):
                with self.subTest(server=server):
                    the_server(**server)
                    cache.clear()
                    body = self.page(self.reader, reverse("person", args=[person.pk]))
                    self.assertContains(body, "Plain Film")
                    self.assertIs("Hidden Film" in body.content.decode(), shown)
                    self.assertIs("Drawn Film" in body.content.decode(), shown)

    def test_what_strangers_see_of_an_inviter_leaves_them_out(self):
        self.assertEqual(invitation_posters(self.author), [self.plain])

    def test_a_shared_recap_leaves_them_out(self):
        data = {
            "year": 2026,
            "films": [
                [movie.pk, NOW.isoformat(), "day", None] for movie in (self.erotica, self.plain)
            ],
            "episodes": [],
            "reviews": 0,
            "grades": [],
            "others": [],
            "finished": [],
            "caught": [],
            "waiting_since": None,
            "before": {},
        }

        self.assertEqual([movie for movie, _ in revive(data).read.films], [self.plain])
