"""An account on a catalogue reads here the way an account on a sibling does.

NeoDB keeps a catalogue of works and logs them as this server logs films: its
accounts therefore get a page here — what they watched, what they mean to watch,
what they said — rather than a card pointing at somebody else's server.

Two things bound it. A catalogue holds more kinds of work than this one does,
and an entry about a book is not something this server can file, show or act on.
And a catalogue's outbox holds the posts themselves where a sibling's holds the
activities that raised them, which is not a reason to read neither.
"""

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from fedi.models import FediRemoteActivity, FediRemoteActor
from fedi.services.remote_sync import sync_remote_actor
from fedi.tests.fakes import resolving_publicly
from fedi.utils import advertises_catalogue, nodeinfo_of_host
from movies.models import Movie

ACTOR_ID = "https://catalogue.example/@bob@catalogue.example/"
WORK = "https://catalogue.example/movie/aBc123"

ACTOR_DOC = {
    "id": ACTOR_ID,
    "type": "Person",
    "preferredUsername": "bob",
    "name": "Bob",
    "outbox": "https://catalogue.example/@bob@catalogue.example/outbox/",
}


def entry(
    index: int, *, work_type: str = "Movie", href: str = WORK, status: str = "complete"
) -> dict:
    """Return a post as a catalogue publishes one: the note itself, tag first."""
    return {
        "id": f"https://catalogue.example/posts/{index}/",
        "type": "Note",
        "attributedTo": ACTOR_ID,
        "content": "<p>finished watching something</p>",
        "published": "2026-08-18T10:00:00+00:00",
        "tag": {"type": work_type, "href": href, "name": "Something"},
        "relatedWith": [
            {
                "id": f"https://catalogue.example/p/{index}",
                "type": "Status",
                "status": status,
                "withRegardTo": href,
                "published": "2026-08-18T10:00:00+00:00",
            }
        ],
    }


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class CataloguePeerSyncTests(TestCase):
    def sync(self, items):
        """Read a catalogue account whose outbox is one page holding ``items``."""

        def walk(_outbox, **_kw):
            yield items, ""

        with (
            patch("fedi.services.remote_sync.fetch_actor", return_value=ACTOR_DOC),
            patch("fedi.services.remote_sync.is_moviebuff_actor", return_value=False),
            patch("fedi.services.remote_sync.is_catalogue_actor", return_value=True),
            patch("fedi.services.remote_sync.collection_pages", side_effect=walk),
            # Nothing here is about resolving a film; that is its own suite.
            patch("fedi.services.movies.fetch_ap_object", return_value=None),
        ):
            return sync_remote_actor(ACTOR_ID)

    def test_a_catalogue_account_has_its_history_read(self):
        # It used to be left alone: only a sibling's outbox was ever opened, so
        # a catalogue account's page here was a name and a follow button.
        result = self.sync([entry(1), entry(2)])

        self.assertTrue(result["read_outbox"])
        self.assertEqual(result["stored"], 2)
        self.assertTrue(FediRemoteActor.objects.get(id=ACTOR_ID).is_catalogue)

    def test_a_post_standing_where_an_activity_should_be_is_still_read(self):
        self.sync([entry(1)])
        stored = FediRemoteActivity.objects.get()

        self.assertEqual(stored.type, "Create")
        # Filed without the slash the catalogue minted it with: the spelling
        # every table joined to this column uses (see ``note_id_of``).
        self.assertEqual(stored.object_id, "https://catalogue.example/posts/1")
        self.assertEqual(stored.payload["object"]["id"], "https://catalogue.example/posts/1/")

    def test_what_it_logged_of_a_book_stays_on_its_own_server(self):
        self.sync(
            [
                entry(1),
                entry(2, work_type="Edition", href="https://catalogue.example/book/1"),
                entry(3, work_type="Album", href="https://catalogue.example/album/1"),
            ]
        )

        kept = [a.object_id for a in FediRemoteActivity.objects.all()]
        self.assertEqual(kept, ["https://catalogue.example/posts/1"])

    def test_a_post_about_nothing_this_server_catalogues_is_not_kept(self):
        chatter = {
            "id": "https://catalogue.example/posts/9/",
            "type": "Note",
            "attributedTo": ACTOR_ID,
            "content": "<p>Good morning</p>",
        }

        self.sync([chatter])

        self.assertFalse(FediRemoteActivity.objects.exists())


class CatalogueDetectionTests(TestCase):
    """What a server has to say about itself to have its entries read."""

    def setUp(self):
        # NodeInfo is fetched at an address that has been checked, so the names
        # here have to look like they are on the public internet.
        resolver = resolving_publicly()
        resolver.start()
        self.addCleanup(resolver.stop)

    def _resp(self, payload):
        class Response:
            def raise_for_status(self):
                return None

            def json(self):
                return payload

        return Response()

    def test_the_protocol_is_what_says_it(self):
        self.assertTrue(advertises_catalogue({"protocols": ["activitypub", "neodb"]}))
        self.assertFalse(advertises_catalogue({"protocols": ["activitypub"]}))
        self.assertFalse(advertises_catalogue({}))

    @patch("fedi.utils.dialling.get")
    def test_a_server_offering_only_the_older_schema_is_still_read(self, get):
        # NeoDB advertises NodeInfo 2.0 and nothing else. Looking only for 2.1
        # decided that a running catalogue was not one.
        get.side_effect = [
            self._resp(
                {
                    "links": [
                        {
                            "rel": "http://nodeinfo.diaspora.software/ns/schema/2.0",
                            "href": "https://catalogue.example/nodeinfo/2.0/",
                        }
                    ]
                }
            ),
            self._resp({"protocols": ["activitypub", "neodb"], "software": {"name": "neodb"}}),
        ]

        self.assertTrue(advertises_catalogue(nodeinfo_of_host("catalogue.example")))


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class CataloguePeerPageTests(TestCase):
    """The page such an account gets, drawn as a member's own page is."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(username="alice", password="pwd")
        self.client.force_login(self.user)
        self.movie = Movie.objects.create(
            tmdb_id=152601, title="Her", release_date="2013-12-18", tmdb_poster_path="/her.jpg"
        )
        self.remote_actor = FediRemoteActor.objects.create(
            id=ACTOR_ID,
            username="bob",
            host="catalogue.example",
            is_moviebuff=False,
            is_catalogue=True,
            last_synced_at=timezone.now(),
        )

    def page(self):
        url = reverse("remote_profile", args=["catalogue.example", "bob"])
        with patch("fedi.views.sync_is_due", return_value=False):
            return self.client.get(url)

    def test_an_account_on_a_catalogue_gets_a_page_of_its_own(self):
        self.assertTrue(self.remote_actor.publishes_entries)

        response = self.page()

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "does not run MovieBuff")

    def test_the_page_says_what_it_will_not_be_showing(self):
        response = self.page()

        self.assertContains(response, "Only films and series")

    def test_its_shelves_are_drawn_from_what_it_logged(self):
        stored = FediRemoteActivity.objects.create(
            remote_actor=self.remote_actor,
            ap_id="https://catalogue.example/posts/1/",
            type="Create",
            payload={"type": "Create", "object": entry(1)},
        )
        # Filed against the film as ingestion files it: a catalogue's note names
        # the work by an address, and which film that is was settled when the
        # entry arrived rather than by the page drawing it.
        FediRemoteActivity.objects.filter(pk=stored.pk).update(movie=self.movie)

        response = self.page()

        self.assertEqual(response.context["counts"]["watched"], 1)

    def stored(self, index: int, movie: Movie, **kwargs) -> None:
        """Store one of the peer's entries, filed against a film as ingestion files it."""
        row = FediRemoteActivity.objects.create(
            remote_actor=self.remote_actor,
            ap_id=f"https://catalogue.example/posts/{index}/",
            type="Create",
            payload={"type": "Create", "object": entry(index, **kwargs)},
        )
        FediRemoteActivity.objects.filter(pk=row.pk).update(movie=movie)

    def test_the_numbers_count_what_the_tabs_show(self):
        """Each tab's number is the length of that tab, and nothing else.

        A catalogue account's page is read against the account's own site, where
        the same numbers are far larger — the outbox holds the latest
        posts and nothing under them. What this server may not do is disagree
        with itself: a number that counts something the tab beside it does not
        list is the one thing a reader can catch us at.
        """
        other = Movie.objects.create(tmdb_id=550, title="Fight Club", release_date="1999-10-15")
        self.stored(1, self.movie)
        self.stored(2, other, status="wishlist")

        counts = self.page().context["counts"]

        self.assertEqual(counts, {"activity": 2, "watching": 0, "watched": 1, "watchlist": 1})
        for tab in ("activity", "watching", "watched", "watchlist"):
            with self.subTest(tab=tab):
                url = reverse("remote_profile", args=["catalogue.example", "bob"])
                with patch("fedi.views.sync_is_due", return_value=False):
                    shown = self.client.get(url, {"tab": tab}).context["page_obj"].object_list
                self.assertEqual(len(shown), counts[tab])
