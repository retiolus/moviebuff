"""A list's post as a NeoDB server receives it.

NeoDB keeps a copy of a collection from the ``Shelf`` a post carries, and drops
the whole post on the first check it fails — in silence, as far as the sender
can tell. :mod:`fedi.tests.neodb` re-implements those checks; these tests hold
every list post of ours to them, and what NeoDB fetches of the titles to the
answers it expects.
"""

from datetime import UTC, datetime
from unittest.mock import patch
from urllib.parse import urlparse

import requests
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from fedi.services.list_notes import INLINE_BUDGET_BYTES, ListedWork, ListHeader, write_list_note
from fedi.tests.fakes import APeer
from fedi.tests.neodb import mirrored, neodb_would_mirror
from fedi.utils import wire_body
from lists.models import List
from lists.selectors import listed_works
from lists.services import entry_add, list_create, list_update
from movies.models import Movie
from tv.models import TvShow

AS2 = "application/activity+json"
EMOJI = "\U0001f3ac"
FILM = ListedWork(url="https://example.com/movies/details/603/", note="")


def url_to_id(url: str) -> str:
    """NeoDB's FediverseInstance.url_to_id (neodb/catalog/sites/fedi.py)."""
    host, path = url.split("://", 1)[1].split("?", 1)[0].split("/", 1)
    return "https://" + host.lower() + "/" + path.removeprefix("api/")


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class NeoDBReadsAListPostTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = get_user_model().objects.create_user(username="alice", password="pwd")

    def header(self, owner=None, **changes) -> ListHeader:
        fields = {
            "url": "https://example.com/lists/12/",
            "items_url": "https://example.com/lists/12/items",
            "title": "Films for a rainy Sunday",
            "description": "Slow ones.",
            "visibility": "public",
            "created_at": datetime(2026, 10, 17, 18, 2, 11, tzinfo=UTC),
            "updated_at": datetime(2026, 11, 1, 19, 24, 17, 654321, tzinfo=UTC),
        }
        return ListHeader(**{**fields, **changes})

    def publish(self, header=None, works=(FILM,), owner=None, **previous):
        with (
            patch("fedi.services.list_notes.enqueue_fanout"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            act, note_uuid = write_list_note(
                owner=owner or self.user,
                header=header or self.header(),
                works=list(works),
                activity=previous.get("activity"),
                note_uuid=previous.get("note_uuid"),
                announce=True,
            )
        return act, note_uuid

    def mirror(self, act, owner=None) -> str:
        return neodb_would_mirror(act.payload, (owner or self.user).fediactor)

    def test_neodb_mirrors_a_public_list_by_reference(self):
        act, _ = self.publish(works=[FILM, FILM])
        shelf = act.payload["object"]["relatedWith"][0]

        self.assertEqual(self.mirror(act), mirrored(0))
        self.assertNotIn("orderedItems", shelf)
        self.assertEqual(shelf["first"], "https://example.com/lists/12/items?page=1")

    def test_neodb_mirrors_a_list_by_reference(self):
        act, _ = self.publish(works=[FILM] * 600)

        self.assertNotIn("orderedItems", act.payload["object"]["relatedWith"][0])
        self.assertEqual(self.mirror(act), mirrored(0))

    def test_neodb_reads_a_followers_list_as_visibility_one_with_its_items_inline(self):
        act, _ = self.publish(self.header(visibility="followers"), [FILM, FILM])

        self.assertEqual(self.mirror(act), mirrored(1))
        self.assertEqual(len(act.payload["object"]["relatedWith"][0]["orderedItems"]), 2)

    def test_neodb_reads_a_followers_list_of_a_capitalised_username_as_its_owners_alone(self):
        # A known limit: Takahē lowercases ``to`` and then looks in it for the
        # followers address as the actor spells it, so the two never meet.
        owner = get_user_model().objects.create_user(username="Alice", password="pwd")
        act, _ = self.publish(self.header(visibility="followers"), owner=owner)

        self.assertEqual(self.mirror(act, owner), mirrored(2))

    def test_neodb_reads_an_unlisted_list_as_public(self):
        # A known limit: NeoDB has no unlisted collection, and files one as public.
        act, _ = self.publish(self.header(visibility="unlisted"))

        self.assertEqual(self.mirror(act), mirrored(0))

    def test_every_tag_and_related_entry_has_a_type(self):
        for visibility in ("public", "unlisted", "followers", "direct"):
            for works in ([], [FILM], [FILM] * 600):
                with self.subTest(visibility=visibility, titles=len(works)):
                    act, _ = self.publish(self.header(visibility=visibility), works)
                    note = act.payload["object"]

                    for entry in [*note.get("tag", []), *note["relatedWith"]]:
                        self.assertIsInstance(entry.get("type"), str)
                    for item in note["relatedWith"][0].get("orderedItems", []):
                        self.assertIsInstance(item.get("type"), str)

    def test_the_envelope_id_is_on_the_authors_host(self):
        act, _ = self.publish()
        shelf = act.payload["object"]["relatedWith"][0]

        self.assertEqual(
            urlparse(shelf["id"]).hostname, urlparse(self.user.fediactor.actor_id).hostname
        )
        self.assertEqual(
            urlparse(act.payload["object"]["id"]).hostname,
            urlparse(act.payload["object"]["attributedTo"]).hostname,
        )

    def test_published_and_updated_parse_as_aware_datetimes(self):
        first, note_uuid = self.publish()
        act, _ = self.publish(self.header(title="Renamed"), activity=first, note_uuid=note_uuid)
        payload = act.payload

        for part in (payload, payload["object"], payload["object"]["relatedWith"][0]):
            for field in ("published", "updated"):
                with self.subTest(part=part["type"], field=field):
                    moment = parse_datetime(part[field])

                    self.assertIsNotNone(moment)
                    self.assertTrue(timezone.is_aware(moment))

    def test_the_updated_of_successive_publications_strictly_increases(self):
        # NeoDB keeps its copy unless ``updated`` is strictly later than the one it
        # holds. Two changes within one microsecond of this server's clock still
        # move it, and the microsecond is written out.
        movie = Movie.objects.create(tmdb_id=603, title="The Matrix")
        frozen = datetime(2026, 11, 1, 19, 24, 17, tzinfo=UTC)
        stamps = []
        with patch("lists.services.timezone.now", return_value=frozen):
            lst = list_create(owner=self.user, title="Rainy", visibility="public")
            previous = {}
            for change in (
                lambda: entry_add(lst=lst, work=movie, by=self.user),
                lambda: list_update(lst=lst, title="Rainy Sundays", description=""),
            ):
                change()
                row = List.objects.get(pk=lst.pk)
                header = self.header(
                    title=row.title, created_at=row.created_at, updated_at=row.updated_at
                )
                act, note_uuid = self.publish(header, **previous)
                previous = {"activity": act, "note_uuid": note_uuid}
                stamps.append(act.payload["object"]["relatedWith"][0]["updated"])

        self.assertEqual(stamps, sorted(set(stamps)))
        self.assertEqual(len(stamps), 2)
        self.assertLess(parse_datetime(stamps[0]), parse_datetime(stamps[1]))

    def test_every_activity_fits_takahes_inbox(self):
        heavy_note = ListedWork(url=FILM.url, note=EMOJI * 1000)
        quoted_note = ListedWork(url=FILM.url, note='"&<' * 333)
        cases = {
            "emoji everywhere": (EMOJI * 255, EMOJI * 2000, [heavy_note] * 3),
            "emoji description, no titles": ("Lists", EMOJI * 2000, []),
            "emoji description, many titles": ("Lists", EMOJI * 2000, [FILM] * 5000),
            "quotes and ampersands": ('"&' * 127, '"&<' * 666, [quoted_note] * 40),
            "cyrillic": ("ж" * 255, "ж" * 2000, [ListedWork(url=FILM.url, note="ж" * 1000)] * 30),
            "at the inline edge": ("Lists", "", [FILM] * 420),
            "just past it": ("Lists", "", [FILM] * 430),
        }
        for name, (title, description, works) in cases.items():
            for visibility in ("public", "followers"):
                with self.subTest(name, visibility=visibility):
                    header = self.header(
                        title=title, description=description, visibility=visibility
                    )
                    first, note_uuid = self.publish(header, works)
                    edit, _ = self.publish(header, works, activity=first, note_uuid=note_uuid)

                    self.assertLessEqual(len(wire_body(edit.payload)), INLINE_BUDGET_BYTES)
                    self.assertTrue(self.mirror(edit).startswith("mirrored"))

    @patch("tv.services.TMDbConnector")
    @patch("movies.services.TMDbConnector")
    def test_the_catalogue_document_answers_neodbs_fetch(self, movie_tmdb, show_tmdb):
        movie_tmdb.return_value.get_movie_details.side_effect = requests.ConnectionError
        show_tmdb.return_value.get_tv_details.side_effect = requests.ConnectionError
        movie = Movie.objects.create(tmdb_id=603, title="The Matrix", overview="")
        show = TvShow.objects.create(tmdb_id=1396, title="Breaking Bad")
        lst = list_create(
            owner=self.user, title="Two", visibility="public", first_work=movie, by=self.user
        )
        entry_add(lst=lst, work=show, by=self.user)

        for url in (work.url for work in listed_works(lst)):
            with self.subTest(url):
                # FediverseInstance.get_json_from_url: a plain GET, this one header.
                response = self.client.get(urlparse(url).path, HTTP_ACCEPT=AS2)

                self.assertEqual(response.status_code, 200)
                self.assertTrue(response["Content-Type"].startswith(AS2))
                document = response.json()
                self.assertEqual(document["id"], url_to_id(url))
                self.assertIn(document["type"].lower(), {"movie", "tvshow"})
        movie_tmdb.assert_not_called()
        show_tmdb.assert_not_called()

    @patch("tv.services.TMDbConnector")
    @patch("movies.services.TMDbConnector")
    def test_neodbs_redirect_probe_is_answered_without_a_refresh(self, movie_tmdb, show_tmdb):
        movie = Movie.objects.create(tmdb_id=603, title="The Matrix", overview="")
        show = TvShow.objects.create(tmdb_id=1396, title="Breaking Bad")

        for path in (reverse("movie_details", args=[movie.id]), reverse("tv_show", args=[show.id])):
            with self.subTest(path):
                # SiteManager.get_redirected_url: a HEAD with requests' own Accept.
                response = self.client.head(path, HTTP_ACCEPT="*/*")

                self.assertEqual(response.status_code, 200)
        movie_tmdb.assert_not_called()
        show_tmdb.assert_not_called()

    def test_the_items_pages_read_as_raw_json_need_no_context_and_no_redirect(self):
        # NeoDB walks a list's titles as plain JSON (fetch_remote_list_members), signed
        # as its own instance actor, whose key we do not hold, and follows no redirect.
        neodb = APeer("https://neodb.example/actor")
        movie = Movie.objects.create(tmdb_id=603, title="The Matrix", overview="")
        show = TvShow.objects.create(tmdb_id=1396, title="Breaking Bad")
        lst = list_create(
            owner=self.user, title="Two", visibility="public", first_work=movie, by=self.user
        )
        entry_add(lst=lst, work=show, by=self.user)

        def walk(url):
            parts = urlparse(url)
            path = f"{parts.path}?{parts.query}" if parts.query else parts.path
            response = self.client.get(path, **neodb.signs(path))
            self.assertEqual(response.status_code, 200, path)
            return response.json()

        shelf = walk(reverse("list_detail", args=[lst.pk]))
        page = walk(shelf["first"])
        collection = walk(page["partOf"])

        self.assertIsInstance(collection["first"], str)
        self.assertEqual(walk(collection["first"]), page)
        self.assertIsInstance(page["orderedItems"], list)
        self.assertEqual(
            [(item.get("type"), item.get("withRegardTo")) for item in page["orderedItems"]],
            [("ShelfItem", work.url) for work in listed_works(lst)],
        )
