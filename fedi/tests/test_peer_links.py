"""An address a peer wrote is drawn as a link only if a browser opens it as a page."""

import re
from html.parser import HTMLParser
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import Client, SimpleTestCase, TestCase, override_settings, tag
from django.urls import reverse
from django.utils import timezone

from fedi.models import (
    FediActivity,
    FediActor,
    FediFollower,
    FediRemoteActivity,
    FediRemoteActor,
    FediRemoteReview,
    FediReply,
)
from fedi.services.movies import upsert_remote_review
from fedi.services.profiles import icon_url
from fedi.services.remote_sync import actor_defaults, record_remote_activity, sync_remote_actor
from fedi.services.replies import actor_brief, ingest_reply, keep_answer_in_thread
from fedi.services.tv import upsert_remote_tv_review
from fedi.utils import written_by
from fedi.utils_remote import peer_link
from movies.models import Movie
from notifications.models import Notification
from notifications.services import notify, remote_brief
from tv.models import FediRemoteTvReview, TvShow

MAL = "https://mal.example/users/mallory"
PUBLIC = "https://www.w3.org/ns/activitystreams#Public"

HOSTILE = (
    "javascript:alert(1)//",
    " JaVaScRiPt:alert(1)//",
    "\tjavascript:alert(1)//",
    "\x01\x1fjavascript:alert(1)//",
    "java\nscript:alert(1)//",
    "data:text/html,<script>alert(1)</script>",
    "DATA:image/svg+xml,<svg onload=alert(1)>",
    "vbscript:msgbox(1)",
    "javascript://mal.example/%0Aalert(1)",
)

# Where the attribute leads a browser, or runs in it.
LINK_ATTRIBUTES = {"href", "src", "srcset", "action", "formaction", "poster", "data-copy-link"}


class _Links(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.found = []

    def handle_starttag(self, tag, attrs):
        self.found += [value or "" for name, value in attrs if name in LINK_ATTRIBUTES]


def scheme_a_browser_reads(address: str) -> str:
    """Read a scheme the way the URL standard does, not the way the code under test does."""
    address = re.sub(r"[\t\r\n]", "", address).lstrip("".join(map(chr, range(0x21))))
    match = re.match(r"([a-zA-Z][a-zA-Z0-9+.-]*):", address)
    return match.group(1).lower() if match else ""


def links_in(response) -> list[str]:
    parser = _Links()
    parser.feed(response.content.decode())
    return parser.found


class _Pages(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.member = get_user_model().objects.create_user("alice", password="pwd")
        self.signed_in = Client()
        self.signed_in.force_login(self.member)

    def assert_nothing_hostile_on(self, *pages, says=()):
        for page in pages:
            for reader in (self.client, self.signed_in):
                with self.subTest(page=page, signed_in=reader is self.signed_in):
                    response = reader.get(page)
                    self.assertEqual(response.status_code, 200)
                    for address in links_in(response):
                        self.assertIn(scheme_a_browser_reads(address), ("", "http", "https"))
        for words in says:
            self.assertContains(self.client.get(pages[0]), words)


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class ReadOffAnOutboxTests(_Pages):
    """A stranger's account, kept as an anonymous visit to its profile keeps it."""

    def read_her_outbox(self, notes, **document):
        actor = {
            "id": MAL,
            "type": "Person",
            "preferredUsername": "mallory",
            "outbox": f"{MAL}/outbox",
            **document,
        }
        page = [
            {"id": f"{note['id']}/create", "type": "Create", "actor": MAL, "object": note}
            for note in notes
        ]
        with (
            patch("fedi.services.remote_sync.fetch_actor", return_value=actor),
            patch("fedi.services.remote_sync.is_moviebuff_actor", return_value=True),
            patch("fedi.services.remote_sync.is_catalogue_actor", return_value=False),
            patch("fedi.services.remote_sync.collection_pages", return_value=iter([(page, "")])),
        ):
            sync_remote_actor(MAL)

    def note(self, number, tag, **over):
        return {
            "id": f"https://mal.example/notes/{number}",
            "type": "Note",
            "attributedTo": MAL,
            "content": "<p>Watched it.</p>",
            "to": [PUBLIC],
            "published": "2026-11-04T10:00:00Z",
            "tag": [tag],
            **over,
        }

    @tag("slow")
    def test_no_page_draws_a_hostile_address_a_note_or_its_author_carries(self):
        for hostile in HOSTILE:
            with self.subTest(hostile=hostile):
                FediRemoteActivity.objects.all().delete()
                self.read_her_outbox(
                    [
                        self.note(
                            1,
                            {"type": "Movie", "href": hostile, "name": "A film", "image": hostile},
                            url=hostile,
                            attachment=[{"type": "Image", "url": hostile}],
                        ),
                        self.note(
                            2,
                            {"type": "TVEpisode", "href": hostile, "name": "A show"},
                            url=hostile,
                            attachment=[{"type": "Image", "url": hostile}],
                        ),
                        self.note(
                            3,
                            {"type": "Movie", "name": "Another film"},
                            content=f'<p><a href="{hostile}">Watched it.</a></p>',
                            url=hostile,
                        ),
                    ],
                    url=hostile,
                    icon={"type": "Image", "url": hostile},
                )
                kept = FediRemoteActivity.objects.order_by("id")
                self.assertEqual(kept.count(), 3)
                self.assert_nothing_hostile_on(
                    reverse("network_timeline"),
                    reverse("remote_profile", args=["mal.example", "mallory"]),
                    *(reverse("remote_note", args=[row.id]) for row in kept),
                    says=("A film", "A show"),
                )

    def test_a_note_or_an_activity_whose_id_is_no_address_is_not_kept(self):
        for hostile in ("javascript://mal.example/%0Aalert(1)", "data://mal.example/x"):
            note = self.note(1, {"type": "Movie", "href": "https://mal.example/m", "name": "F"})
            with self.subTest(hostile=hostile):
                self.read_her_outbox([{**note, "id": hostile}])
                record_remote_activity(
                    MAL, {"id": hostile, "type": "Create", "actor": MAL, "object": note}
                )
                record_remote_activity(
                    MAL,
                    {
                        "id": "https://mal.example/activities/1",
                        "type": "Create",
                        "actor": MAL,
                        "object": {**note, "id": hostile},
                    },
                )
                self.assertFalse(FediRemoteActivity.objects.exists())

    def test_the_next_address_the_note_gives_stands_in_for_a_hostile_one(self):
        self.read_her_outbox(
            [
                self.note(
                    1,
                    {"type": "Movie", "href": "javascript:alert(1)//", "name": "A film"},
                    url="http://mal.example/page/1",
                ),
                self.note(2, {"type": "Movie", "href": "javascript:alert(1)//", "name": "Two"}),
            ],
        )
        feed = self.client.get(reverse("network_timeline"))

        self.assertContains(feed, '<a href="http://mal.example/page/1">A film</a>', html=True)
        self.assertContains(feed, '<a href="https://mal.example/notes/2">Two</a>', html=True)

    def test_an_honest_address_is_drawn_as_it_was_written(self):
        work = "https://mal.example/movie/1"
        self.read_her_outbox(
            [self.note(1, {"type": "Movie", "href": work, "name": "A film"}, url=work + "/page")],
            url="https://mal.example/@mallory",
            icon={"type": "Image", "url": "https://mal.example/me.png"},
        )
        kept = FediRemoteActivity.objects.get()
        post = self.client.get(reverse("remote_note", args=[kept.id]))

        self.assertContains(post, f'href="{work}"')
        self.assertContains(post, f'<link rel="canonical" href="{work}/page">')
        self.assertContains(post, 'src="https://mal.example/me.png"')
        self.assertEqual(FediRemoteActor.objects.get().profile_url, "https://mal.example/@mallory")


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class RowsAlreadyStoredTests(_Pages):
    """What older code kept is still in the tables, and drawing has to refuse it."""

    def setUp(self):
        super().setUp()
        self.peer = FediRemoteActor.objects.create(
            id=MAL,
            username="mallory",
            host="mal.example",
            display_name="Mallory",
            is_moviebuff=True,
            avatar_url="javascript:alert(1)//",
            profile_url="javascript:alert(2)//",
        )

    def stored_note(self, note_id="javascript://mal.example/%0Aalert(1)", **note):
        return FediRemoteActivity.objects.create(
            remote_actor=self.peer,
            ap_id=f"https://mal.example/activities/{FediRemoteActivity.objects.count()}",
            type="Create",
            payload={
                "type": "Create",
                "actor": MAL,
                "object": {
                    "id": note_id,
                    "type": "Note",
                    "attributedTo": MAL,
                    "to": [PUBLIC],
                    "published": "2026-11-04T10:00:00Z",
                    **note,
                },
            },
        )

    def test_a_card_built_from_a_stored_payload_draws_none_of_it(self):
        tags = (
            {"type": "Movie", "name": "A film"},
            {"type": "Movie", "href": " JaVaScRiPt:alert(3)//", "name": "A film"},
            {"type": "TVEpisode", "href": "javascript:alert(3)//", "name": "A show"},
        )
        rows = [self.stored_note(url="data:text/html,x", tag=[tag]) for tag in tags]
        # On the host this server answers for, which is what a post of ours is told by.
        rows.append(
            self.stored_note(
                note_id="javascript://example.com/%0Aalert(1)",
                tag=[{"type": "Movie", "name": "A film"}],
            )
        )

        self.assert_nothing_hostile_on(
            reverse("remote_profile", args=["mal.example", "mallory"]),
            *(reverse("remote_note", args=[row.id]) for row in rows),
        )

    def test_a_title_with_nowhere_to_lead_is_named_without_a_link(self):
        for note, words in (
            ({"tag": [{"type": "Movie", "href": "data:,x", "name": "A film"}]}, "A film"),
            (
                {
                    "tag": [{"type": "TVEpisode", "href": "data:,x", "name": "A show"}],
                    "tv": {"type": "episode", "season_number": 1, "episode_number": 2},
                },
                "S01E02",
            ),
            (
                {
                    "tag": [{"type": "TVSeason", "href": "data:,x", "name": "A show"}],
                    "tv": {"type": "season", "season_number": 3},
                },
                "Season 3",
            ),
        ):
            with self.subTest(words=words):
                post = self.client.get(reverse("remote_note", args=[self.stored_note(**note).id]))

                self.assertContains(post, words)
                self.assertNotContains(post, 'href=""')

    def test_a_post_nothing_could_be_read_off_offers_no_such_original(self):
        row = self.stored_note(note_id="javascript:alert(1)//", tag=[])

        with patch("fedi.cards.note_action", side_effect=ValueError("odd")):
            with self.assertLogs("fedi.utils", "ERROR"):
                post = self.client.get(reverse("remote_note", args=[row.id]))

        self.assertContains(post, "This post could not be shown here.")
        self.assertNotIn("javascript:", " ".join(links_in(post)))

    def test_a_profile_draws_no_such_picture_or_original_whichever_its_server(self):
        for flags in (
            {"is_moviebuff": False, "is_catalogue": False},
            {"is_moviebuff": False, "is_catalogue": True},
        ):
            with self.subTest(**flags):
                FediRemoteActor.objects.filter(pk=MAL).update(**flags)
                page = reverse("remote_profile", args=["mal.example", "mallory"])
                self.assert_nothing_hostile_on(page)
                self.assertNotContains(self.client.get(page), "Open the original profile")

    def test_a_profile_still_opens_an_honest_original(self):
        FediRemoteActor.objects.filter(pk=MAL).update(
            is_moviebuff=False, profile_url="https://mal.example/@mallory"
        )
        page = self.client.get(reverse("remote_profile", args=["mal.example", "mallory"]))

        self.assertContains(page, 'href="https://mal.example/@mallory"')

    def test_a_film_page_draws_no_such_review_address(self):
        movie = Movie.objects.create(tmdb_id=603, title="A film", tmdb_poster_path="")
        FediRemoteReview.objects.create(
            audience="public",
            ap_id="javascript://mal.example/%0Aalert(1)",
            remote_actor=self.peer,
            movie=movie,
            review="Theirs.",
            url="javascript:alert(1)//",
        )
        self.assert_nothing_hostile_on(reverse("movie_details", args=[movie.id]), says=("Theirs.",))

    def test_a_series_page_draws_no_such_review_address(self):
        show = TvShow.objects.create(tmdb_id=1, title="A show")
        # An account with no name to reach here by falls back on the addresses it gave.
        nameless = FediRemoteActor.objects.create(
            id="https://mal.example/users/nameless",
            username="",
            host="",
            avatar_url="javascript:alert(1)//",
            profile_url="javascript:alert(2)//",
        )
        for author in (self.peer, nameless):
            FediRemoteTvReview.objects.create(
                audience="public",
                ap_id=f"javascript://mal.example/%0Aalert({author.pk})",
                remote_actor=author,
                show=show,
                watch_state="complete",
                review="Theirs.",
                url="javascript:alert(1)//",
            )
        self.assert_nothing_hostile_on(reverse("tv_show", args=[show.id]), says=("Theirs.",))

    def test_an_address_on_our_own_host_is_no_post_of_ours_unless_it_opens_a_page(self):
        hostile = "javascript://example.com/%0Aalert(1)"
        movie = Movie.objects.create(tmdb_id=604, title="A film", tmdb_poster_path="")
        FediRemoteReview.objects.create(
            audience="public", ap_id=hostile, remote_actor=self.peer, movie=movie, review="Theirs."
        )
        show = TvShow.objects.create(tmdb_id=2, title="A show")
        FediRemoteTvReview.objects.create(
            audience="public",
            ap_id=hostile,
            remote_actor=self.peer,
            show=show,
            watch_state="complete",
            review="Theirs.",
        )
        row = self.stored_note(note_id=hostile, tag=[{"type": "Movie", "name": "A film"}])
        self.an_answer(hostile)

        self.assert_nothing_hostile_on(reverse("movie_details", args=[movie.id]), says=("Theirs.",))
        self.assert_nothing_hostile_on(reverse("tv_show", args=[show.id]), says=("Theirs.",))
        self.assert_nothing_hostile_on(reverse("remote_note", args=[row.id]))

    def an_answer(self, note_id):
        return FediReply.objects.create(
            parent_note_id=note_id,
            ap_id="javascript://mal.example/%0Aalert(4)",
            author_actor_id=MAL,
            author_username="mallory",
            author_display_name="Mallory",
            author_avatar_url="javascript:alert(5)//",
            author_profile_url="javascript:alert(6)//",
            content_html="<p>An answer.</p>",
            published=timezone.now(),
            audience="public",
            raw={},
        )

    def test_an_answer_draws_no_such_author_or_original(self):
        note_id = "https://mal.example/notes/1"
        row = self.stored_note(note_id=note_id, tag=[{"type": "Movie", "name": "A film"}])
        FediRemoteActivity.objects.filter(pk=row.pk).update(object_id=note_id)
        self.an_answer(note_id)
        nameless = FediReply.objects.create(
            parent_note_id=note_id,
            ap_id="https://mal.example/answers/2",
            author_actor_id="https://mal.example/",
            author_username="",
            author_display_name="Nobody",
            author_profile_url="javascript:alert(7)//",
            content_html="<p>Another.</p>",
            published=timezone.now(),
            audience="public",
            raw={},
        )
        self.assertTrue(nameless.pk)

        page = reverse("remote_note", args=[row.id])
        self.assert_nothing_hostile_on(page, says=("An answer.", "Another."))

    def test_a_list_of_followers_draws_no_such_picture(self):
        actor = FediActor.objects.get(user=self.member)
        FediFollower.objects.create(
            actor=actor,
            remote_actor_id="https://mal.example/users/other",
            inbox="https://mal.example/inbox",
            avatar_url="javascript:alert(1)//",
            state=FediFollower.ACCEPTED,
        )
        FediFollower.objects.create(
            actor=actor,
            remote_actor_id=MAL,
            inbox="https://mal.example/inbox",
            state=FediFollower.ACCEPTED,
        )
        page = reverse("followers", args=["alice"])
        response = self.signed_in.get(page)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "mal.example")
        self.assertNotIn("javascript:", " ".join(links_in(response)))

    def test_an_account_search_draws_no_such_picture(self):
        self.an_answer("https://example.com/notes/1")
        FediFollower.objects.create(
            actor=FediActor.objects.get(user=self.member),
            remote_actor_id="https://mal.example/users/mallory2",
            inbox="https://mal.example/inbox",
            avatar_url="javascript:alert(1)//",
        )
        response = self.signed_in.get(reverse("search"), {"q": "@mallory"})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "mallory")
        self.assertNotIn("javascript:", " ".join(links_in(response)))


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class WrittenDownTests(_Pages):
    """What is kept from now on is checked as it is kept."""

    def test_an_actor_document_keeps_no_such_profile_or_picture(self):
        for hostile in HOSTILE:
            with (
                self.subTest(hostile=hostile),
                patch("fedi.services.remote_sync.is_moviebuff_actor", return_value=False),
                patch("fedi.services.remote_sync.is_catalogue_actor", return_value=False),
            ):
                kept = actor_defaults(
                    MAL, {"id": MAL, "url": hostile, "icon": {"url": hostile}, "name": "M"}
                )
                self.assertEqual(kept["profile_url"], "")
                self.assertEqual(kept["avatar_url"], "")

    def test_a_picture_is_read_past_a_hostile_one_in_every_shape(self):
        good = "https://mal.example/me.png"
        for icon, expected in (
            ("javascript:alert(1)", ""),
            ({"url": "javascript:alert(1)"}, ""),
            ({"url": ["not", "a", "string"]}, ""),
            (good, good),
            ({"url": good}, good),
            (["javascript:alert(1)", good], good),
            ([{"url": "data:,x"}, {"url": good}], good),
            (None, ""),
        ):
            with self.subTest(icon=icon):
                self.assertEqual(icon_url({"icon": icon}), expected)

    def test_an_answers_author_is_kept_by_the_addresses_a_browser_opens(self):
        kept = actor_brief({"id": MAL, "url": "javascript:alert(1)//", "icon": {"url": "data:,x"}})

        self.assertEqual(kept["author_profile_url"], MAL)
        self.assertEqual(kept["author_avatar_url"], "")

    def test_an_answer_whose_id_is_no_address_is_refused(self):
        hostile = "javascript://mal.example/%0Aalert(1)"

        self.assertFalse(written_by(MAL, {"id": hostile, "attributedTo": MAL}))
        self.assertTrue(written_by(MAL, {"id": f"{MAL}/1", "attributedTo": MAL}))
        ours = "https://example.com/notes/1"
        FediActivity.objects.create(
            actor=self.member.fediactor,
            ap_id="https://example.com/activity/1",
            object_id=ours,
            type="Create",
            visibility="public",
            payload={"object": {"id": ours, "type": "Note"}},
        )
        answer = {"inReplyTo": ours, "attributedTo": MAL, "content": "<p>Hello</p>"}

        self.assertIsNone(ingest_reply({**answer, "id": hostile}, author={"id": MAL}))
        self.assertFalse(FediReply.objects.exists())
        self.assertIsNotNone(ingest_reply({**answer, "id": f"{MAL}/1"}, author={"id": MAL}))

    def test_an_answer_filed_off_an_accounts_row_keeps_none_of_what_the_row_holds(self):
        peer = FediRemoteActor.objects.create(
            id=MAL,
            username="mallory",
            host="mal.example",
            avatar_url="javascript:alert(1)//",
            profile_url="javascript:alert(2)//",
        )
        ours = "https://example.com/notes/1"
        FediActivity.objects.create(
            actor=self.member.fediactor,
            ap_id="https://example.com/activity/1",
            object_id=ours,
            type="Create",
            visibility="public",
            payload={"object": {"id": ours, "type": "Note"}},
        )

        kept = keep_answer_in_thread(
            peer, {"id": f"{MAL}/1", "inReplyTo": ours, "attributedTo": MAL, "content": "Hi"}
        )

        self.assertEqual(kept.author_avatar_url, "")
        self.assertEqual(kept.author_profile_url, MAL)

    def test_a_review_keeps_no_such_address(self):
        peer = FediRemoteActor.objects.create(id=MAL, username="mallory", host="mal.example")
        movie = Movie.objects.create(tmdb_id=603, title="A film", tmdb_poster_path="")
        show = TvShow.objects.create(tmdb_id=1, title="A show")
        film = {
            "id": "https://mal.example/notes/1",
            "url": "javascript:alert(1)//",
            "rating": 4.0,
            "movie": {"tmdb_id": movie.tmdb_id},
        }
        series = {
            "id": "https://mal.example/notes/2",
            "url": "javascript:alert(1)//",
            "rating": 4.0,
            "tv": {"type": "show", "tmdb_id": show.tmdb_id},
        }

        self.assertEqual(upsert_remote_review(peer, film).url, "")
        self.assertEqual(upsert_remote_tv_review(peer, series).url, "")

    def test_an_account_found_by_its_handle_keeps_no_such_picture(self):
        document = {"id": MAL, "preferredUsername": "mallory", "icon": {"url": "data:,x"}}
        link = {"rel": "self", "type": "application/activity+json", "href": MAL}
        with (
            patch(
                "fedi.services.webfinger.webfinger_document",
                return_value=(200, {"links": [link]}),
            ),
            patch("fedi.services.webfinger.fetch_actor", return_value=document),
        ):
            found = self.signed_in.get(reverse("search"), {"q": "@mallory@mal.example"})

        self.assertContains(found, "@mallory@mal.example")
        self.assertNotIn("data:", " ".join(links_in(found)))
        self.assertEqual(FediRemoteActor.objects.get(id=MAL).avatar_url, "")

    def test_a_notification_draws_no_such_face_or_subject(self):
        document = {
            "id": MAL,
            "preferredUsername": "mallory",
            "url": "javascript:alert(1)//",
            "icon": {"url": "javascript:alert(2)//"},
        }
        for number, hostile in enumerate(HOSTILE):
            row = notify(
                self.member,
                kind=Notification.MENTION,
                ap_id=f"https://mal.example/activities/{number}",
                actor=remote_brief(document),
                subject_url=hostile,
                subject_text="Hello",
            )
            self.assertIsNotNone(row)
        response = self.signed_in.get(reverse("notifications"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Hello")
        for address in links_in(response):
            self.assertIn(scheme_a_browser_reads(address), ("", "http", "https"))


class PeerLinkTests(SimpleTestCase):
    def test_refuses_whatever_is_not_a_web_address_with_a_host(self):
        for address in (
            *HOSTILE,
            "\x00javascript:alert(1)",
            " javascript:alert(1)",
            "https:javascript:alert(1)",
            "https:///no-host",
            "https://",
            "https://[not-an-ipv6/",
            "//mal.example/x",
            "/relative",
            "ftp://mal.example/x",
            "",
            None,
            7,
            ["https://mal.example/x"],
            {"href": "https://mal.example/x"},
        ):
            with self.subTest(address=address):
                self.assertEqual(peer_link(address), "")

    def test_keeps_a_web_address_as_it_was_written(self):
        for address in (
            "https://mal.example/x?y=1#z",
            "http://mal.example/x",
            "HTTPS://MAL.example/x",
            "https://[2001:db8::1]/x",
        ):
            with self.subTest(address=address):
                self.assertEqual(peer_link(address), address)
