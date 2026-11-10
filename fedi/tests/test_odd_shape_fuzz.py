"""Odd-shaped notes and actors, through the real walk and the real pages.

Nothing here says what an odd shape does: only that the walk goes on past it, that
every page holding it answers, and that it got there without the page's last guard
having to step in (see :func:`fedi.utils.costing_only_the_note`). A shape that needs
the guard is a card lost to a cause that can be fixed, and is named here by its field.
"""

import copy
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import Client, TestCase, override_settings, tag
from django.urls import reverse

from fedi.models import FediFollowing, FediRemoteActivity, FediRemoteActor, FediReply
from fedi.services.remote_sync import sync_remote_actor
from fedi.tests.test_odd_shaped_notes import MAL, PUBLIC
from tv.models import TvEpisode, TvSeason, TvShow, TvWatchlist

SHOW = 95396
ODD_VALUES = (
    True,
    5,
    10**30,
    "",
    "abc",
    "a/b",
    "https://[",
    "https://example.com/movies/details/" + "9" * 30,
    {"a": 1},
    {"id": "https://[", "href": 5, "type": {}},
    [1],
    [{"type": {}, "href": "https://["}],
)
A_FILM = {
    "tag": [{"type": "Movie", "href": "https://mal.example/movie/1", "name": "A film"}],
    "movie": {"tmdb_id": 42},
}
A_MARK = {
    "tag": [],
    "relatedWith": [
        {
            "id": "https://mal.example/mark/1",
            "type": "Status",
            "status": "complete",
            "withRegardTo": "https://mal.example/movie/1",
            "href": "https://mal.example/mark/1",
            "published": "2026-11-04T10:00:00Z",
        }
    ],
}
AN_EPISODE = {
    "tag": [],
    "tv": {"type": "episode", "tmdb_id": SHOW, "season_number": 1, "episode_number": 1},
}
A_LIST = {
    "tag": [],
    "relatedWith": [
        {
            "id": "https://mal.example/lists/1",
            "type": "Shelf",
            "name": "Desert",
            "content": "Some",
            "href": "https://mal.example/lists/1",
            "published": "2026-11-04T10:00:00Z",
            "updated": "2026-11-04T10:00:00Z",
            "totalItems": 0,
            "orderedItems": [],
        }
    ],
}
# Each field beside what makes the note reach the code reading it.
NOTE_FIELDS = (
    ("attributedTo", A_FILM),
    ("content", A_FILM),
    ("summary", A_FILM),
    ("url", A_FILM),
    ("url", {"tag": [], "tv": {"tmdb_id": SHOW}}),
    ("published", A_FILM),
    ("to", A_FILM),
    ("inReplyTo", A_FILM),
    ("tag.0", A_FILM),
    ("tag.0.type", A_FILM),
    ("tag.0.href", A_FILM),
    ("tag.0.name", A_FILM),
    ("movie", A_FILM),
    ("movie.tmdb_id", A_FILM),
    ("movie.imdb_id", A_FILM),
    ("movie.external_resources", A_FILM),
    ("movie.ids", A_FILM),
    ("tv", AN_EPISODE),
    ("tv.type", AN_EPISODE),
    ("tv.tmdb_id", AN_EPISODE),
    ("tv.ids", AN_EPISODE),
    ("tv.season_number", AN_EPISODE),
    ("tv.episode_number", AN_EPISODE),
    ("tv.watched", AN_EPISODE),
    ("relatedWith", A_MARK),
    ("relatedWith.0.type", A_MARK),
    ("relatedWith.0.status", A_MARK),
    ("relatedWith.0.withRegardTo", A_MARK),
    ("relatedWith.0.name", A_LIST),
    ("relatedWith.0.content", A_LIST),
    ("relatedWith.0.href", A_LIST),
    ("relatedWith.0.totalItems", A_LIST),
)
ACTOR_FIELDS = ("preferredUsername", "name", "summary", "url", "icon", "outbox", "type")


def _set(note: dict, field: str, value) -> None:
    *path, last = (int(part) if part.isdigit() else part for part in field.split("."))
    held = note
    for part in path:
        held = held[part]
    held[last] = copy.deepcopy(value)


def _note(number: int, **fields) -> dict:
    return {
        "id": f"https://mal.example/notes/{number}",
        "type": "Note",
        "attributedTo": MAL,
        "content": f"<p>Note {number}</p>",
        "to": [PUBLIC],
        "published": "2026-11-04T10:00:00Z",
        **copy.deepcopy(fields),
    }


def _outbox_of(notes: list[dict]) -> list[dict]:
    return [
        {
            "id": f"https://mal.example/create/{position}",
            "type": "Create",
            "actor": MAL,
            "object": note,
        }
        for position, note in enumerate(notes)
    ]


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class OddShapesThroughTheWalkAndThePagesTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        member = get_user_model().objects.create_user("alice", password="pwd")
        self.member = Client()
        self.member.force_login(member)
        # A series to be spared on, so the page places every card it draws.
        show = TvShow.objects.create(tmdb_id=SHOW, title="Severance")
        season = TvSeason.objects.create(show=show, season_number=1, episode_count=9)
        TvEpisode.objects.create(season=season, episode_number=1, name="Good News")
        TvWatchlist.objects.create(user=member, show=show)
        FediFollowing.objects.create(
            actor=member.fediactor, remote_actor_id=MAL, state=FediFollowing.ACCEPTED
        )

    def walk(self, notes: list[dict], **document) -> None:
        document = {
            "id": MAL,
            "type": "Person",
            "preferredUsername": "mallory",
            "outbox": f"{MAL}/outbox",
            **document,
        }
        with (
            patch("fedi.services.remote_sync.fetch_actor", return_value=document),
            patch("fedi.services.remote_sync.is_moviebuff_actor", return_value=True),
            patch("fedi.services.remote_sync.is_catalogue_actor", return_value=False),
            patch("fedi.answers.chase_answered_note"),
            patch(
                "fedi.services.remote_sync.collection_pages",
                return_value=iter([(_outbox_of(notes), "")]),
            ),
        ):
            sync_remote_actor(MAL)

    def assert_every_page_answers(self):
        network = reverse("network_timeline")
        username = FediRemoteActor.objects.get(id=MAL).username
        profile = reverse("remote_profile", args=["mal.example", username])
        feeds = [
            network,
            f"{network}?page=2",
            profile,
            f"{profile}?page=2",
            f"{profile}?tab=watched",
            f"{profile}?tab=watchlist",
        ]
        for page in feeds:
            for reader in (self.client, self.member):
                with self.subTest(page=page, signed_in=reader is self.member):
                    self.assertEqual(reader.get(page).status_code, 200)
        self.assertEqual(self.member.get(reverse("subscribed_timeline")).status_code, 200)
        # The member only: a guest's page of a post is the same, placed for nobody.
        for kept in FediRemoteActivity.objects.values_list("pk", flat=True):
            page = reverse("remote_note", args=[kept])
            with self.subTest(page=page):
                self.assertLess(self.member.get(page).status_code, 500)

    @tag("slow")
    def test_no_odd_field_ends_the_walk_or_a_page_or_needs_the_guard(self):
        last = _note(9999)
        for field, shape in NOTE_FIELDS:
            with self.subTest(field=field, shape=sorted(shape)):
                FediRemoteActivity.objects.all().delete()
                FediReply.objects.all().delete()
                notes = []
                for number, value in enumerate(ODD_VALUES):
                    note = _note(number * 2, **shape)
                    _set(note, field, value)
                    # Newest first: the answer is kept before what it answers.
                    answers = {"inReplyTo": note["id"]}
                    notes += [_note(number * 2 + 1, **answers), note]
                with (
                    self.assertNoLogs("fedi.utils", "ERROR"),
                    self.assertNoLogs("fedi.services.remote_sync", "ERROR"),
                ):
                    self.walk([*notes, last])
                    self.assert_every_page_answers()
                self.assertTrue(FediRemoteActivity.objects.filter(object_id=last["id"]).exists())

    @tag("slow")
    def test_no_odd_field_of_an_actor_ends_the_walk_or_a_page_or_needs_the_guard(self):
        kept = _note(1, **A_FILM)
        for field in ACTOR_FIELDS:
            for value in ODD_VALUES:
                with self.subTest(field=field, value=value):
                    with (
                        self.assertNoLogs("fedi.utils", "ERROR"),
                        self.assertNoLogs("fedi.services.remote_sync", "ERROR"),
                    ):
                        self.walk([kept], **{field: value})
                        self.assert_every_page_answers()

    def test_no_odd_actor_found_on_its_server_ends_the_page_finding_her(self):
        answer = (
            200,
            {"links": [{"rel": "self", "type": "application/activity+json", "href": MAL}]},
        )
        for field in ACTOR_FIELDS:
            for value in ODD_VALUES:
                with self.subTest(field=field, value=value):
                    FediRemoteActor.objects.all().delete()
                    cache.clear()
                    document = {"id": MAL, "type": "Person", "preferredUsername": "mallory"}
                    with (
                        patch("fedi.services.webfinger.webfinger_document", return_value=answer),
                        patch(
                            "fedi.services.webfinger.fetch_actor",
                            return_value={**document, field: value},
                        ),
                        patch("fedi.services.remote_sync.is_moviebuff_actor", return_value=True),
                        patch("fedi.services.remote_sync.is_catalogue_actor", return_value=False),
                        patch("fedi.views._queue"),
                    ):
                        page = reverse("remote_profile", args=["mal.example", "mallory"])
                        self.assertEqual(self.client.get(page).status_code, 200)

    def test_no_odd_webfinger_answer_ends_the_page_finding_her(self):
        for links in (5, "abc", {"a": 1}, [5], [[]], [{"rel": {}, "type": []}], [{"rel": "self"}]):
            with self.subTest(links=links):
                cache.clear()
                with patch(
                    "fedi.services.webfinger.webfinger_document",
                    return_value=(200, {"links": links}),
                ):
                    page = reverse("remote_profile", args=["mal.example", "nobody"])
                    self.assertEqual(self.client.get(page).status_code, 404)
