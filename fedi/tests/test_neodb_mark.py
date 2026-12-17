"""A mark as NeoDB actually publishes one, read here as an entry of ours.

The payload is what neodb.social served on 2026-08-18, kept whole on purpose.
"""

from unittest.mock import patch

from django.template.loader import render_to_string
from django.test import TestCase, override_settings
from django.utils import translation

from fedi.cards import NOTE, build_card, note_action, note_movie
from fedi.services.movies import WATCHED, ensure_movie_from_note
from fedi.services.pieces import mark_in
from fedi.services.tv import ensure_subject_from_note
from fedi.tests.fakes import ServedBody, resolving_publicly
from fedi.utils import AP_ACCEPT, fetch_ap_object
from movies.models import Movie, MovieAlias
from tv.models import TvEpisode, TvSeason, TvShow

WORK = "https://neodb.social/movie/0NWnd19YM31Ze9WBXt1m0i"
COVER = "https://neodb.social/m/movie/2021/09/140227e919.jpg"
POST = "https://neodb.social/@retiolus@neodb.social/posts/610410801835897664/"
WHO = "https://neodb.social/@retiolus@neodb.social/"
TITLE = "Pirates of the Caribbean: The Curse of the Black Pearl"


def neodb_note(**overrides) -> dict:
    """Return a NeoDB mark, spelled the way NeoDB spells one."""
    note = {
        "id": POST,
        "type": "Note",
        "attributedTo": WHO,
        "content": f'<p>finished watching <a href="{WORK}">{TITLE}</a> 🌕🌕🌕🌕🌗</p>',
        "published": "2026-08-12T16:54:35.972Z",
        # One object, not a list of one.
        "tag": {"type": "Movie", "href": WORK, "image": COVER, "name": TITLE},
        "to": "as:Public",
        "relatedWith": [
            {
                "id": "https://neodb.social/p/0GBGplyJRBKAyYqL0mYmo3",
                "type": "Status",
                "status": "complete",
                "withRegardTo": WORK,
                "attributedTo": WHO,
                "href": "https://neodb.social/p/0GBGplyJRBKAyYqL0mYmo3",
                "published": "2026-08-12T16:54:35.972743+00:00",
                "updated": "2026-08-12T16:54:35.978228+00:00",
            },
            {
                "id": "https://neodb.social/p/06vEKkCi3Pt23Y7F3lH9oJ",
                "type": "Rating",
                "best": 10,
                "value": 9,
                "worst": 1,
                "withRegardTo": WORK,
                "attributedTo": WHO,
                "href": "https://neodb.social/p/06vEKkCi3Pt23Y7F3lH9oJ",
                "published": "2026-08-12T16:54:36.020253+00:00",
                "updated": "2026-08-12T16:54:36.022254+00:00",
            },
        ],
    }
    note.update(overrides)
    return note


def catalogue_entry(**overrides) -> dict:
    """Return the document NeoDB serves at the address its ``tag`` points to."""
    data = {
        "id": WORK,
        "type": "Movie",
        "url": WORK,
        # No ``name``: a catalogue says ``title``, and says it several ways.
        "title": TITLE,
        "display_title": TITLE,
        "description": "A blacksmith and a pirate.",
        "cover_image_url": COVER,
        "imdb": "tt0325980",
        "external_resources": [
            {"url": "https://movie.douban.com/subject/1298070/"},
            {"url": "https://www.imdb.com/title/tt0325980/"},
            {"url": "https://www.themoviedb.org/movie/22"},
        ],
    }
    data.update(overrides)
    return data


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class NeodbMarkTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.movie = Movie.objects.create(
            tmdb_id=22,
            imdb_id="tt0325980",
            title=TITLE,
            overview="A blacksmith and a pirate.",
            release_date="2003-07-09",
            tmdb_poster_path="/pirates.jpg",
        )

    def test_the_work_is_read_off_a_tag_sent_as_one_object(self):
        MovieAlias.objects.create(movie=self.movie, url=WORK)

        self.assertEqual(ensure_movie_from_note(neodb_note()), self.movie)

    def test_the_note_names_the_work_a_lone_tag_names(self):
        self.assertEqual(note_movie(neodb_note()), (TITLE, WORK))

    def test_the_mark_is_read_whole(self):
        mark = mark_in(neodb_note())

        self.assertEqual(mark.status, "complete")
        self.assertEqual(mark.rating, 4.5)
        self.assertEqual(mark.work, WORK)
        self.assertEqual(note_action(neodb_note()), WATCHED)

    def test_a_card_shows_our_film_once_the_work_is_ours(self):
        MovieAlias.objects.create(movie=self.movie, url=WORK)
        card = build_card(neodb_note(), movie=self.movie)

        self.assertEqual(card["title"], TITLE)
        self.assertEqual(card["poster"], self.movie.poster_url_small)
        self.assertEqual(card["href"], f"/movies/details/{self.movie.id}/")
        self.assertEqual(card["rating"], 4.5)
        self.assertEqual(card["state"], WATCHED)

    def test_a_card_falls_back_to_the_cover_the_tag_carries(self):
        # A catalogue attaches nothing to the post: the only picture hangs on the work.
        card = build_card(neodb_note())

        self.assertEqual(card["poster"], COVER)
        self.assertEqual(card["headline"], TITLE)

    def test_a_film_given_up_is_said_on_its_card_and_filed_nowhere(self):
        comment = "Got 45 mins in and this was so uncomfortable I had to stop it"
        # The sentence is never searched: a title saying "watched" files nothing either.
        for title in (TITLE, "Unwatched"):
            with self.subTest(title=title):
                given_up = neodb_note(
                    content=f'<p>stopped watching <a href="{WORK}">{title}</a> <br>{comment}</p>',
                    relatedWith=[
                        {"type": "Status", "status": "dropped", "withRegardTo": WORK},
                        {"type": "Comment", "content": comment, "withRegardTo": WORK},
                    ],
                )
                card = build_card(given_up, movie=self.movie)
                with translation.override("en"):
                    said = render_to_string("moviebuff/partials/activity_verb.html", {"card": card})

                self.assertEqual(note_action(given_up), NOTE)
                self.assertEqual(card["state"], "dropped")
                self.assertIn("gave up on a movie", said)
                self.assertEqual(card["review"], comment)
                self.assertEqual(card["content_html"], "")

    def test_the_catalogue_entry_is_read_for_the_film_it_describes(self):
        with patch("fedi.services.movies.fetch_ap_object", return_value=catalogue_entry()):
            found = ensure_movie_from_note(neodb_note(), allow_fetch=True)

        self.assertEqual(found, self.movie)

    def test_a_film_nobody_here_holds_is_catalogued_as_tmdb_describes_it(self):
        self.movie.delete()

        with (
            patch("fedi.services.movies.fetch_ap_object", return_value=catalogue_entry()),
            patch("fedi.services.movies.TMDbConnector") as connector,
        ):
            connector.return_value.get_movie_details.return_value = {
                "id": 22,
                "title": TITLE,
                "release_date": "2003-07-09",
                "poster_path": "/pirates.jpg",
            }
            found = ensure_movie_from_note(neodb_note(), allow_fetch=True)

        self.assertEqual(found.title, TITLE)
        self.assertEqual(found.tmdb_id, 22)
        self.assertEqual(found.tmdb_poster_path, "/pirates.jpg")

    def test_a_book_is_not_a_film_however_it_is_catalogued(self):
        book = {"type": "Edition", "href": "https://neodb.social/book/1", "name": "Dune"}

        with patch("fedi.services.movies.fetch_ap_object") as fetch:
            fetch.return_value = {"id": "https://neodb.social/book/1", "type": "Edition"}
            found = ensure_movie_from_note(neodb_note(tag=book), allow_fetch=True)

        self.assertIsNone(found)


class CatalogueFetchTests(TestCase):
    """What this server asks for when it goes and looks at a peer's document."""

    def test_a_document_is_asked_for_in_both_spellings_and_no_parameters(self):
        # NeoDB answers ``application/activity+json`` with the entry, ``profile=`` with HTML.
        # The name is answered here, not by the resolver: no network needed.
        with (
            resolving_publicly(),
            patch("fedi.utils.signed_get") as get,
        ):
            get.return_value.status_code = 200
            get.return_value.raw = ServedBody(b"{}")
            fetch_ap_object(WORK)

        asked = get.call_args.kwargs["headers"]["Accept"]
        self.assertEqual(asked, AP_ACCEPT)
        self.assertTrue(asked.startswith("application/activity+json"))
        self.assertNotIn(";", asked)


SEASON = "https://neodb.social/tv/season/1w1lMpMeBGQmbqiPKYmVXM"
EPISODE = "https://neodb.social/tv/episode/43owyL35yE1HjuHKde94oO"


def neodb_tv_note(href: str = SEASON, work_type: str = "TVSeason") -> dict:
    """Return a NeoDB shelf mark about a series, tag first and bare."""
    return {
        "id": "https://neodb.social/@retiolus@neodb.social/posts/610410801835897999/",
        "type": "Note",
        "attributedTo": WHO,
        "content": '<p>wants to watch <a href="…">Severance Season 1</a></p>',
        "published": "2026-08-18T19:00:00+00:00",
        "tag": {"type": work_type, "href": href, "name": "Severance Season 1"},
        "relatedWith": {
            "id": "https://neodb.social/p/9",
            "type": "Status",
            "status": "wishlist",
            "withRegardTo": href,
            "published": "2026-08-18T19:00:00+00:00",
        },
    }


def season_entry(**overrides) -> dict:
    """Return the document NeoDB serves for a season, as it really serves it."""
    data = {
        "id": SEASON,
        "type": "TVSeason",
        "title": "Severance Season 1",
        "display_title": "Severance Season 1",
        "season_number": 1,
        "episode_count": 9,
        "parent_uuid": "4R9QW6VMMkZzK3LESoTTrz",
        # The season's own IMDb number, which is not the series'.
        "imdb": "tt11280740",
        "cover_image_url": "https://neodb.social/m/item/tmdb_tvseason/severance.jpg",
        "external_resources": [
            {"url": "https://movie.douban.com/subject/34885342/"},
            {"url": "https://bgm.tv/subject/375024"},
            {"url": "https://www.themoviedb.org/tv/95396/season/1"},
        ],
    }
    data.update(overrides)
    return data


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class NeodbTvMarkTests(TestCase):
    """A series mark from a catalogue, filed under the series this server holds."""

    @classmethod
    def setUpTestData(cls):
        cls.show = TvShow.objects.create(tmdb_id=95396, title="Severance")

    def setUp(self):
        self.season = TvSeason.objects.create(
            show=self.show, season_number=1, episode_count=9, translations={}, credits_read=True
        )
        for number in range(1, 10):
            TvEpisode.objects.create(season=self.season, episode_number=number)

    def resolve(self, note: dict, entry=None):
        with (
            patch("fedi.services.tv.fetch_ap_object", return_value=entry),
            patch("tv.services.catalogue.TMDbConnector"),
        ):
            return ensure_subject_from_note(note, allow_fetch=True)

    def test_a_season_is_resolved_by_the_address_its_catalogue_lists(self):
        skybridge = "https://bridge.neodb.net/catalog/tv_season/tmdbId-95396-season-1"
        catalogues = {
            "NeoDB": (SEASON, season_entry()),
            # Skybridge relays Bluesky reviews and numbers a season only in its TMDB address.
            "Skybridge": (
                skybridge,
                {
                    "id": skybridge,
                    "type": "TVSeason",
                    "category": "tv",
                    "external_resources": [{"url": "https://www.themoviedb.org/tv/95396/season/1"}],
                },
            ),
        }
        for catalogue, (href, entry) in catalogues.items():
            with self.subTest(catalogue):
                self.assertEqual(self.resolve(neodb_tv_note(href), entry), self.season)

    def test_the_address_is_remembered_so_a_page_never_asks_again(self):
        self.resolve(neodb_tv_note(), season_entry())

        with patch("fedi.services.tv.fetch_ap_object") as fetch:
            found = ensure_subject_from_note(neodb_tv_note())

        self.assertEqual(found, self.season)
        fetch.assert_not_called()

    def test_a_document_speaking_for_another_address_is_refused(self):
        impostor = season_entry(id="https://neodb.social/tv/season/somethingelse")

        self.assertIsNone(self.resolve(neodb_tv_note(), impostor))

    def test_an_episode_stays_unresolved_rather_than_guessed_at(self):
        # Its document names no series, only the season above it, by an identifier of the peer's
        # own.
        entry = {
            "id": EPISODE,
            "type": "TVEpisode",
            "episode_number": 1,
            "parent_uuid": "1w1lMpMeBGQmbqiPKYmVXM",
            "external_resources": [{"url": "https://www.imdb.com/title/tt11650328/"}],
        }

        self.assertIsNone(self.resolve(neodb_tv_note(EPISODE, "TVEpisode"), entry))

    def test_a_card_drawn_from_it_stays_on_this_server(self):
        self.resolve(neodb_tv_note(), season_entry())
        card = build_card(neodb_tv_note())

        self.assertEqual(card["href"], self.season.get_absolute_url())
        self.assertEqual(card["state"], "watchlist")
