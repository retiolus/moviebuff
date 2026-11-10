"""A post is whatever shape its server gave it, and a page drawing it still answers."""

from unittest.mock import patch
from urllib.parse import quote

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import OperationalError
from django.http import Http404
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from fedi import spoilers as fedi_spoilers
from fedi import views as fedi_views
from fedi.answers import answered_id
from fedi.audience import ONLY_ME, shown_as
from fedi.cards import note_action, note_moment
from fedi.models import (
    FediActivity,
    FediFollower,
    FediRemoteActivity,
    FediRemoteActor,
    FediRemoteReview,
    FediReply,
)
from fedi.selectors import reply_author
from fedi.services.pieces import catalogue_tag, external_urls
from fedi.services.profiles import refresh_follower_records
from fedi.services.remote_sync import record_remote_activity, sync_remote_actor
from fedi.services.replies import actor_brief, ingest_reply, keep_answer_in_thread
from fedi.services.tv import ensure_subject_from_note, note_subject, tv_reference
from fedi.services.webfinger import discover_actor
from fedi.shelves import title_named_by
from fedi.spoilers import guard
from fedi.utils import read_each_note
from fedi.utils_remote import is_local_iri, local_movie_id, local_movie_id_in
from movies.models import Movie
from tv.models import FediRemoteTvReview, TvSeason, TvShow, TvWatchlist
from tv.utils_remote import local_show_id, local_tv_subject

MAL = "https://mal.example/users/mallory"
PUBLIC = "https://www.w3.org/ns/activitystreams#Public"
A_TITLE = [{"type": "Movie", "href": "https://mal.example/movie/1", "name": "A film"}]


def a_note(**over) -> dict:
    return {
        "id": "https://mal.example/notes/1",
        "type": "Note",
        "attributedTo": MAL,
        "content": "<p>Watched a film.</p>",
        "to": [PUBLIC],
        "published": "2026-11-04T10:00:00Z",
        "tag": A_TITLE,
        **over,
    }


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class PagesDrawingAnOddNoteTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.member = get_user_model().objects.create_user("alice", password="pwd")
        self.signed_in = Client()
        self.signed_in.force_login(self.member)
        # With a series to be spared on, the page also places every card it draws.
        self.show = TvShow.objects.create(tmdb_id=95396, title="Severance")
        self.season = TvSeason.objects.create(show=self.show, season_number=1, episode_count=9)
        TvWatchlist.objects.create(user=self.member, show=self.show)

    def read_her_outbox(self, *notes: dict, **document):
        """Keep the notes as a visit to her profile does, nobody here following her."""
        document = {
            "id": MAL,
            "type": "Person",
            "preferredUsername": "mallory",
            "outbox": f"{MAL}/outbox",
            **document,
        }
        activities = [
            {
                "id": f"https://mal.example/create/{position}/{quote(str(note['id']), safe='')}",
                "type": "Create",
                "actor": MAL,
                "object": note,
            }
            for position, note in enumerate(notes)
        ]
        with (
            patch("fedi.services.remote_sync.fetch_actor", return_value=document),
            patch("fedi.services.remote_sync.is_moviebuff_actor", return_value=True),
            patch("fedi.services.remote_sync.is_catalogue_actor", return_value=False),
            patch(
                "fedi.services.remote_sync.collection_pages",
                return_value=iter([(activities, "")]),
            ),
        ):
            sync_remote_actor(MAL)
        return FediRemoteActivity.objects.filter(object_id=notes[0]["id"]).first()

    def assert_every_page_answers(self, kept):
        pages = (
            reverse("network_timeline"),
            reverse("remote_profile", args=["mal.example", "mallory"]),
            reverse("remote_note", args=[kept.id]),
        )
        for page in pages:
            for reader in (self.client, self.signed_in):
                with self.subTest(page=page, signed_in=reader is self.signed_in):
                    self.assertEqual(reader.get(page).status_code, 200)

    def test_a_feed_draws_a_note_whose_author_is_an_object_or_a_list(self):
        for attributed in ({"id": MAL, "type": "Person"}, [MAL], [{"id": MAL}]):
            with self.subTest(attributed=attributed):
                FediRemoteActivity.objects.all().delete()
                kept = self.read_her_outbox(a_note(attributedTo=attributed))
                self.assertTrue(kept.listed)
                self.assert_every_page_answers(kept)
                self.assertContains(self.client.get(reverse("network_timeline")), "A film")

    def test_a_feed_draws_a_note_whose_series_level_is_not_a_word(self):
        for level in ({"a": 1}, ["show"], 3):
            with self.subTest(level=level):
                FediRemoteActivity.objects.all().delete()
                kept = self.read_her_outbox(a_note(movie=None, tv={"type": level}, tag=[]))
                self.assert_every_page_answers(kept)

    def test_an_answer_to_a_post_whose_episode_numbers_are_no_numbers_is_placed(self):
        for numbers in (
            {"type": "season", "season_number": "abc"},
            {"type": "season", "season_number": ""},
            {"type": "season", "season_number": {"a": 1}},
            {"type": "season", "season_number": [1]},
            {"type": "episode", "season_number": 1, "episode_number": "abc"},
            {"type": "episode", "season_number": 1, "episode_number": [1]},
        ):
            with self.subTest(numbers=numbers):
                FediRemoteActivity.objects.all().delete()
                FediReply.objects.all().delete()
                answered = a_note(
                    id="https://mal.example/notes/a",
                    tag=[],
                    tv={"tmdb_id": self.show.tmdb_id, **numbers},
                )
                answer = a_note(id="https://mal.example/notes/b", inReplyTo=answered["id"])
                kept = self.read_her_outbox(answer, answered)
                self.assertTrue(
                    FediRemoteActivity.objects.filter(object_id=answered["id"]).exists()
                )
                self.assert_every_page_answers(kept)

    def test_a_film_whose_external_resources_are_no_list_is_read_and_drawn(self):
        for odd in (True, 1, 5, 1.5):
            with self.subTest(odd=odd):
                FediRemoteActivity.objects.all().delete()
                kept = self.read_her_outbox(
                    a_note(movie={"tmdb_id": 42, "external_resources": odd})
                )
                self.assert_every_page_answers(kept)

    def test_a_note_whose_address_cannot_be_read_is_kept_and_drawn(self):
        for address in ("https://[", "http://[", "//[", "https://℀/x"):
            with self.subTest(in_tag=address):
                FediRemoteActivity.objects.all().delete()
                kept = self.read_her_outbox(
                    a_note(tag=[{"type": "Movie", "href": address, "name": "A film"}])
                )
                self.assert_every_page_answers(kept)
            with self.subTest(in_url=address):
                FediRemoteActivity.objects.all().delete()
                kept = self.read_her_outbox(
                    a_note(movie=None, tag=[], tv={"tmdb_id": self.show.tmdb_id}, url=address)
                )
                self.assert_every_page_answers(kept)

    def test_a_mark_about_an_address_that_cannot_be_read_is_kept_and_drawn(self):
        for address in ("https://[", "//[", "https://℀/x"):
            with self.subTest(address=address):
                FediRemoteActivity.objects.all().delete()
                kept = self.read_her_outbox(
                    a_note(
                        tag=[],
                        relatedWith=[
                            {
                                "id": "https://mal.example/mark/1",
                                "type": "Status",
                                "status": "complete",
                                "withRegardTo": address,
                                "published": "2026-11-04T10:00:00Z",
                            }
                        ],
                    )
                )
                self.assertIsNotNone(kept)
                self.assert_every_page_answers(kept)

    def test_a_note_linking_a_film_past_every_row_is_drawn(self):
        for past in (
            "https://example.com/movies/details/" + "9" * 30,
            "/movies/details/" + "9" * 30,
        ):
            with self.subTest(url=past):
                FediRemoteActivity.objects.all().delete()
                self.assert_every_page_answers(self.read_her_outbox(a_note(url=past)))

    def test_a_name_no_address_can_hold_falls_back_on_the_end_of_her_address(self):
        for name in ("a/b", "../..", ["mallory"], {"a": 1}, 5):
            with self.subTest(name=name):
                kept = self.read_her_outbox(a_note(), preferredUsername=name)
                self.assertEqual(FediRemoteActor.objects.get(id=MAL).username, "mallory")
                self.assert_every_page_answers(kept)

    def test_a_name_stored_before_it_was_read_costs_the_link_to_her_page(self):
        kept = self.read_her_outbox(a_note())
        FediRemoteActor.objects.filter(id=MAL).update(username="a/b")

        for reader in (self.client, self.signed_in):
            for page in (reverse("network_timeline"), reverse("remote_note", args=[kept.id])):
                with self.subTest(page=page, signed_in=reader is self.signed_in):
                    drawn = reader.get(page)
                    self.assertContains(drawn, "A film")
                    self.assertContains(drawn, "@a/b@mal.example")

    def test_pages_listing_her_answer_a_name_stored_before_it_was_read(self):
        self.read_her_outbox(a_note())
        FediRemoteActor.objects.filter(id=MAL).update(username="a/b")
        movie = Movie.objects.create(title="A film", tmdb_id=42)
        FediRemoteReview.objects.create(
            remote_actor_id=MAL,
            ap_id="https://mal.example/notes/1",
            movie=movie,
            rating=4,
            review="Fine.",
            published="2026-11-04T10:00:00Z",
            audience="public",
        )
        FediRemoteTvReview.objects.create(
            remote_actor_id=MAL,
            ap_id="https://mal.example/notes/1",
            show=self.show,
            rating=4,
            review="Fine.",
            published="2026-11-04T10:00:00Z",
            audience="public",
        )
        for reader in (self.client, self.signed_in):
            for page in (
                reverse("movie_details", args=[movie.id]),
                reverse("tv_show", args=[self.show.id]),
            ):
                with self.subTest(page=page, signed_in=reader is self.signed_in):
                    self.assertContains(reader.get(page), "Fine.")
        FediReply.objects.create(
            ap_id="https://mal.example/notes/9",
            parent_note_id="https://mal.example/notes/1",
            author_actor_id=MAL,
            author_username="a/b",
            content_html="<p>hi</p>",
            published="2026-11-04T10:00:00Z",
        )
        self.assertContains(self.client.get(reverse("search"), {"q": "@a/b"}), "a/b")
        self.assertContains(self.client.get(reverse("search"), {"q": "a/b"}), "a/b")

    def test_a_follower_whose_name_no_address_can_hold_can_still_be_sent_away(self):
        self.read_her_outbox(a_note())
        FediRemoteActor.objects.filter(id=MAL).update(username="a/b")
        FediFollower.objects.create(
            actor=self.member.fediactor,
            remote_actor_id=MAL,
            inbox=f"{MAL}/inbox",
            state=FediFollower.ACCEPTED,
        )
        page = reverse("followers", args=["alice"])

        self.assertEqual(self.client.get(page).status_code, 200)
        owner = self.signed_in.get(page)
        self.assertContains(owner, "@a/b@mal.example")
        self.assertContains(owner, reverse("remove_follower", args=["alice"]))

    def test_a_summary_that_is_not_a_string_is_none(self):
        for summary in (True, 5, ["hi"], {"a": 1}):
            with self.subTest(summary=summary):
                self.read_her_outbox(a_note(), summary=summary)
                self.assertEqual(FediRemoteActor.objects.get(id=MAL).summary, "")

    def test_an_outbox_that_is_no_address_is_not_read(self):
        for outbox in ("https://[", "a/b", "javascript://mal.example/x", 5):
            with self.subTest(outbox=outbox):
                FediRemoteActivity.objects.all().delete()
                self.assertIsNone(self.read_her_outbox(a_note(), outbox=outbox))
                self.assertEqual(FediRemoteActor.objects.get(id=MAL).username, "mallory")

    def test_a_display_name_that_is_not_a_word_is_none(self):
        for name in (["Mallory"], {"a": 1}, 5):
            with self.subTest(name=name):
                kept = self.read_her_outbox(a_note(), name=name)
                self.assertEqual(FediRemoteActor.objects.get(id=MAL).display_name, "mallory")
                self.assert_every_page_answers(kept)

    def test_a_note_whose_words_are_not_a_string_is_kept_and_drawn(self):
        for content in (True, 5, ["Watched"], {"a": 1}):
            with self.subTest(content=content):
                FediRemoteActivity.objects.all().delete()
                kept = self.read_her_outbox(a_note(content=content))
                self.assertIsNotNone(kept)
                self.assert_every_page_answers(kept)
                self.assertNotContains(
                    self.client.get(reverse("network_timeline")),
                    "This post could not be shown here.",
                )

    def test_a_note_whose_address_is_no_address_is_refused_and_holds_up_none_after_it(self):
        then = a_note(id="https://mal.example/notes/2")
        for odd in (True, 5, 1.5, ["https://mal.example/notes/1"], {"id": "https://mal.example/1"}):
            with self.subTest(odd=odd):
                FediRemoteActivity.objects.all().delete()
                self.read_her_outbox(a_note(id=odd), then)
                self.assertEqual(
                    list(FediRemoteActivity.objects.values_list("object_id", flat=True)),
                    [then["id"]],
                )

    def test_an_answer_whose_target_is_no_address_answers_nothing(self):
        for odd in (True, 5, ["https://example.com/notes/1"], {"href": 5}, "https://["):
            with self.subTest(odd=odd):
                FediRemoteActivity.objects.all().delete()
                kept = self.read_her_outbox(a_note(inReplyTo=odd))
                self.assertEqual(kept.answers, "")
                self.assertFalse(FediReply.objects.exists())
                self.assert_every_page_answers(kept)

    def test_a_row_kept_by_an_older_rule_with_no_address_for_an_address_is_drawn(self):
        self.read_her_outbox(a_note())
        for odd in (True, 5, ["https://mal.example/notes/1"], {"id": 5}):
            with self.subTest(odd=odd):
                kept = FediRemoteActivity.objects.create(
                    ap_id=f"https://mal.example/kept/{quote(str(odd), safe='')}",
                    remote_actor_id=MAL,
                    type="Create",
                    payload={"type": "Create", "actor": MAL, "object": a_note(id=odd)},
                )
                self.assert_every_page_answers(kept)
                kept.delete()

    def test_a_note_that_cannot_be_filed_stays_kept_and_holds_up_none_after_it(self):
        first, then = a_note(), a_note(id="https://mal.example/notes/2")
        with (
            patch("fedi.services.remote_sync.file_entry", side_effect=[TypeError("odd"), True]),
            self.assertLogs("fedi.services.remote_sync", "ERROR"),
        ):
            self.read_her_outbox(first, then)

        self.assertEqual(FediRemoteActivity.objects.count(), 2)

    def test_a_note_refused_on_the_way_in_holds_up_none_after_it(self):
        first, then = a_note(), a_note(id="https://mal.example/notes/2")
        with (
            patch(
                "fedi.services.remote_sync.written_by", side_effect=[AttributeError("odd"), True]
            ),
            self.assertLogs("fedi.services.remote_sync", "ERROR"),
        ):
            self.read_her_outbox(then, first)

        self.assertEqual(
            list(FediRemoteActivity.objects.values_list("object_id", flat=True)), [first["id"]]
        )

    def test_a_database_in_trouble_ends_the_walk_rather_than_passing_over_its_notes(self):
        with (
            patch("fedi.services.remote_sync._store", side_effect=OperationalError("gone")),
            self.assertRaises(OperationalError),
        ):
            self.read_her_outbox(a_note())

    def test_a_tag_whose_type_is_not_a_word_names_nothing_and_stops_nothing(self):
        odd = [{"type": {"a": 1}, "href": "https://mal.example/x"}, *A_TITLE]
        kept = self.read_her_outbox(a_note(tag=odd))

        self.assertEqual(catalogue_tag(kept.payload["object"]), A_TITLE[0])
        self.assert_every_page_answers(kept)

    def test_a_sender_page_draws_an_answer_whose_address_is_not_a_string(self):
        FediRemoteActor.objects.create(
            id=MAL, username="mallory", host="mal.example", is_moviebuff=True
        )
        ours = FediActivity.objects.create(
            actor=self.member.fediactor,
            ap_id="https://example.com/activity/1",
            object_id="https://example.com/notes/1",
            type="Create",
            visibility="public",
            payload={
                "id": "https://example.com/activity/1",
                "type": "Create",
                "actor": self.member.fediactor.actor_id,
                "to": [PUBLIC],
                "object": {
                    "id": "https://example.com/notes/1",
                    "type": "Note",
                    "attributedTo": self.member.fediactor.actor_id,
                    "to": [PUBLIC],
                    "content": "Watched a film.",
                },
            },
        )
        ingest_reply(
            {
                "id": "https://mal.example/notes/2",
                "type": "Note",
                "attributedTo": MAL,
                "inReplyTo": ours.object_id,
                "content": "<p>hi</p>",
                "to": [PUBLIC],
                "published": "2026-11-04T10:00:00Z",
                "url": {"href": "https://mal.example/notes/2"},
            },
            author={"id": MAL, "preferredUsername": "mallory", "url": MAL},
        )
        self.assertEqual(FediReply.objects.count(), 1)

        page = reverse("remote_profile", args=["mal.example", "mallory"])
        self.assertEqual(self.client.get(page).status_code, 200)

    def test_a_card_nothing_can_be_read_off_costs_that_card_alone(self):
        self.read_her_outbox(a_note())
        self.read_her_outbox(a_note(id="https://mal.example/notes/2"))

        with (
            patch("fedi.cards.note_action", side_effect=[TypeError("odd"), "note"]),
            self.assertLogs("fedi.utils", "ERROR"),
        ):
            page = self.client.get(reverse("network_timeline"))

        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "This post could not be shown here.")
        self.assertContains(page, "A film")

    def test_a_post_page_nothing_can_be_read_off_still_answers(self):
        kept = self.read_her_outbox(a_note())

        for reader in (self.client, self.signed_in):
            with (
                patch("fedi.cards.note_action", side_effect=TypeError("odd")),
                self.assertLogs("fedi.utils", "ERROR"),
            ):
                page = reader.get(reverse("remote_note", args=[kept.id]))
            self.assertContains(page, "This post could not be shown here.")


@override_settings(ACTIVITYPUB_DOMAIN="https://example.com")
class ReadingOddAddressesTests(SimpleTestCase):
    def test_an_address_that_cannot_be_read_names_nothing_of_ours(self):
        for address in ("https://[", "//[", "https://℀/x", "/movies/details/" + "9" * 30):
            with self.subTest(address=address):
                self.assertIsNone(local_movie_id(address))
                self.assertIsNone(local_movie_id_in(f'<a href="{address}">a film</a>'))
        self.assertIsNone(local_movie_id("/movies/details/" + "9" * 5000))
        self.assertFalse(is_local_iri("https://["))

    def test_an_address_that_cannot_be_read_names_no_series_of_ours(self):
        for address in ("https://[", "//[", "https://℀/x", 5, ["/tv/show/1"], {"a": 1}):
            with self.subTest(address=address):
                self.assertIsNone(local_tv_subject(address))
                self.assertIsNone(local_show_id(address))
        self.assertIsNone(local_show_id("/tv/show/" + "9" * 5000))
        self.assertIsNone(local_tv_subject("/tv/show/" + "9" * 5000))

    def test_an_address_of_ours_still_names_its_film(self):
        self.assertEqual(local_movie_id("https://example.com/movies/details/42/"), 42)
        self.assertEqual(local_movie_id(f"/movies/details/{2**63 - 1}"), 2**63 - 1)


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class AStepThatRaisesCostsOnlyItsNoteTests(TestCase):
    """Whatever the next odd shape raises, and wherever: nothing here names one."""

    ODD = "https://mal.example/notes/odd"
    FINE = "https://mal.example/notes/fine"

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.member = get_user_model().objects.create_user("alice", password="pwd")
        self.signed_in = Client()
        self.signed_in.force_login(self.member)
        self.show = TvShow.objects.create(tmdb_id=95396, title="Severance")
        TvWatchlist.objects.create(user=self.member, show=self.show)
        peer = FediRemoteActor.objects.create(
            id=MAL, username="mallory", host="mal.example", is_moviebuff=True
        )
        self.posts = {
            address: record_remote_activity(
                peer.id,
                {
                    "id": f"{address}/create",
                    "type": "Create",
                    "actor": MAL,
                    "object": a_note(id=address, content=f"<p>Words of {address[-4:]}</p>"),
                },
                chase_answers=False,
            )
            for address in (self.ODD, self.FINE)
        }

    def pages(self):
        return (
            reverse("network_timeline"),
            reverse("remote_profile", args=["mal.example", "mallory"]),
        )

    def assert_both_are_drawn(self):
        for page in self.pages():
            for reader in (self.client, self.signed_in):
                with self.subTest(page=page, signed_in=reader is self.signed_in):
                    drawn = reader.get(page)
                    self.assertContains(drawn, "Words of /odd")
                    self.assertContains(drawn, "Words of fine")

    def assert_its_page_answers(self):
        page = reverse("remote_note", args=[self.posts[self.ODD].id])
        for reader in (self.client, self.signed_in):
            with self.subTest(page=page, signed_in=reader is self.signed_in):
                self.assertContains(reader.get(page), "Words of /odd")

    def raises_on_the_odd_note(self, real):
        """Return a stand-in for a page's read: it fails for any batch holding the odd note."""

        def read(notes, *args, **kwargs):
            if self.ODD in repr(notes):
                raise TypeError("odd")
            return real(notes, *args, **kwargs)

        return read

    def test_reading_a_note_for_its_film(self):
        for step in ("ensure_movie_from_note", "_movie_id_from_links"):
            real = getattr(fedi_views, step)
            with (
                self.subTest(step=step),
                patch.object(fedi_views, step, side_effect=self.raises_on_the_odd_note(real)),
                self.assertLogs("fedi.utils", "ERROR"),
            ):
                self.assert_both_are_drawn()
                self.assert_its_page_answers()

    def test_reading_a_page_of_notes_at_once(self):
        for step in ("answering", "list_previews", "replies_under", "reactions_for"):
            real = getattr(fedi_views, step)
            with (
                self.subTest(step=step),
                patch.object(fedi_views, step, side_effect=self.raises_on_the_odd_note(real)),
                self.assertLogs("fedi.utils", "ERROR"),
            ):
                self.assert_both_are_drawn()
                if step != "replies_under":
                    self.assert_its_page_answers()

    def test_naming_who_wrote_a_note(self):
        with (
            patch.object(fedi_views, "remote_author", side_effect=TypeError("odd")),
            self.assertLogs("fedi.utils", "ERROR"),
        ):
            self.assert_both_are_drawn()
            self.assert_its_page_answers()

    def test_reading_the_thread_under_a_post(self):
        with (
            patch.object(fedi_views, "_reply_tree", side_effect=TypeError("odd")),
            self.assertLogs("fedi.utils", "ERROR"),
        ):
            self.assert_its_page_answers()

    def test_reading_the_post_it_answers(self):
        answer = a_note(id=self.ODD, inReplyTo=self.FINE, content="<p>Words of /odd</p>")
        self.posts[self.ODD].payload = {**self.posts[self.ODD].payload, "object": answer}
        self.posts[self.ODD].save()
        with (
            patch.object(fedi_views, "_movie_id_from_links", side_effect=TypeError("odd")),
            self.assertLogs("fedi.utils", "ERROR"),
        ):
            self.assert_its_page_answers()

    def test_placing_a_card_folds_it_alone(self):
        real = fedi_spoilers._about

        def about(card):
            if card.get("note_id") == self.ODD:
                raise TypeError("odd")
            return real(card)

        for page in (*self.pages(), reverse("remote_note", args=[self.posts[self.ODD].id])):
            with (
                self.subTest(page=page),
                patch.object(fedi_spoilers, "_about", side_effect=about),
                self.assertLogs("fedi.utils", "ERROR"),
            ):
                drawn = self.signed_in.get(page)
                self.assertContains(drawn, "This post may give something away", count=1)
                self.assertContains(drawn, "Words of /odd")

    def test_dropping_the_name_of_what_it_answers_folds_it_and_drops_the_title(self):
        card = {
            "note_id": self.ODD,
            "answering": {"title": "S01E01 The Ending", "note": {"id": self.FINE}},
            "show_id": self.show.id,
            "kind": "season",
            "details": {"season_number": 1},
        }
        with (
            patch.object(fedi_spoilers, "_unname", side_effect=TypeError("odd")),
            self.assertLogs("fedi.utils", "ERROR"),
        ):
            guard([card], self.member)

        self.assertEqual(card["spoiler"], {"unplaced": True})
        self.assertEqual(card["answering"]["title"], "")


class ReadEachNoteTests(SimpleTestCase):
    def test_a_page_read_at_once_is_read_once(self):
        calls = []

        def read(notes):
            calls.append(notes)
            return {note: note * 2 for note in notes}

        self.assertEqual(read_each_note(read, iter([1, 2])), {1: 2, 2: 4})
        self.assertEqual(calls, [[1, 2]])

    def test_a_page_that_cannot_be_is_read_one_by_one_without_what_raises(self):
        def read(notes):
            if 2 in notes:
                raise TypeError("odd")
            return {note: note * 2 for note in notes}

        with self.assertLogs("fedi.utils", "ERROR"):
            self.assertEqual(read_each_note(read, [1, 2, 3]), {1: 2, 3: 6})


class ReadingOddWordsTests(SimpleTestCase):
    def test_a_note_whose_words_are_not_a_string_says_nothing(self):
        for content in (True, 5, 1.5, ["Watched"], {"a": 1}):
            with self.subTest(content=content):
                self.assertEqual(note_action({"content": content}), "note")
                self.assertIsNone(note_moment({"content": content}))


class ReadingOddAnswersTests(SimpleTestCase):
    def test_answered_id_reads_a_string_or_an_object_naming_one(self):
        address = "https://mal.example/notes/1"
        self.assertEqual(answered_id({"inReplyTo": f"{address}/"}), address)
        self.assertEqual(answered_id({"inReplyTo": {"id": address}}), address)
        for odd in (None, "", 5, [address], {"id": 5}, "https://["):
            with self.subTest(odd=odd):
                self.assertEqual(answered_id({"inReplyTo": odd}), "")

    def test_an_answer_whose_address_is_no_address_is_not_kept(self):
        for odd in (5, [MAL], {"id": MAL}, "https://["):
            with self.subTest(odd=odd):
                note = {"id": odd, "inReplyTo": "https://example.com/notes/1"}
                self.assertIsNone(ingest_reply(note, author={"id": MAL}))
                self.assertIsNone(
                    keep_answer_in_thread(FediRemoteActor(id=MAL, host="mal.example"), note)
                )


class WebFingerAnswersTests(SimpleTestCase):
    def test_links_of_any_shape_lead_to_nobody(self):
        for links in (5, "abc", [5], [[]], [{"rel": {}, "type": []}], [{"rel": "self"}]):
            with (
                self.subTest(links=links),
                patch(
                    "fedi.services.webfinger.webfinger_document",
                    return_value=(200, {"links": links}),
                ),
                self.assertRaises(Http404),
            ):
                discover_actor("mallory", "mal.example")

    def test_a_single_link_where_a_list_was_due_still_leads_to_her(self):
        link = {"rel": "self", "type": "application/activity+json", "href": MAL}
        document = {"id": MAL, "name": ["Mallory"], "preferredUsername": "a/b"}
        with (
            patch(
                "fedi.services.webfinger.webfinger_document", return_value=(200, {"links": link})
            ),
            patch("fedi.services.webfinger.fetch_actor", return_value=document),
        ):
            self.assertEqual(
                discover_actor("mallory", "mal.example"), (MAL, document, "mallory", "")
            )


class ActorDocumentsTests(TestCase):
    def test_a_follower_keeps_its_name_when_its_document_names_nothing_in_words(self):
        member = get_user_model().objects.create_user("alice", password="pwd")
        follower = FediFollower.objects.create(
            actor=member.fediactor, remote_actor_id=MAL, inbox=f"{MAL}/inbox", display_name="Mal"
        )
        refresh_follower_records(MAL, {"id": MAL, "name": ["Mallory"]})
        follower.refresh_from_db()
        self.assertEqual(follower.display_name, "Mal")

    def test_a_reply_carries_no_name_that_is_not_a_word_or_cannot_be_an_address(self):
        for name in ("a/b", ["a"], {"a": 1}, 5):
            with self.subTest(name=name):
                brief = actor_brief({"id": MAL, "preferredUsername": name})
                self.assertEqual(brief["author_username"], "")
                self.assertEqual(brief["author_display_name"], "")
        self.assertEqual(actor_brief({"id": MAL, "name": ["Mallory"]})["author_display_name"], "")

    def test_an_answer_whose_author_names_nothing_is_named_from_the_address(self):
        author = reply_author(FediReply(author_actor_id=MAL, author_username=""))
        self.assertEqual(author["handle"], "@mallory@mal.example")


class ReadingOddFieldsTests(TestCase):
    def test_external_resources_are_read_only_where_a_peer_sent_some(self):
        address = {"url": "https://www.themoviedb.org/movie/42"}
        for carried, urls in (
            (address, [address["url"]]),
            ([address, 1, {"url": 2}], [address["url"]]),
            (True, []),
            (5, []),
            ("https://www.themoviedb.org/movie/42", []),
        ):
            with self.subTest(carried=carried):
                self.assertEqual(external_urls({"external_resources": carried}), urls)

    def test_numbers_that_are_none_name_no_subject_under_a_show(self):
        show = TvShow.objects.create(tmdb_id=95396, title="Severance")
        TvSeason.objects.create(show=show, season_number=1, episode_count=9)
        for numbers in ({"season_number": "abc"}, {"season_number": 1, "episode_number": ""}):
            with self.subTest(numbers=numbers):
                note = {"tv": {"type": "episode", "tmdb_id": 95396, **numbers}}
                self.assertIsNone(ensure_subject_from_note(note))

    def test_a_tmdb_id_that_is_no_number_names_no_title(self):
        # A film with no TMDB id must not answer to an id that could not be read.
        Movie.objects.create(title="Local only", tmdb_id=None)
        TvShow.objects.create(title="Local only", tmdb_id=None)
        for extension in ("movie", "tv"):
            for odd in ("", "abc", [1], {"a": 1}, float("inf")):
                with self.subTest(extension=extension, odd=odd):
                    note = {extension: {"tmdb_id": odd}}
                    self.assertEqual(title_named_by(note), (None, None))

    def test_a_post_of_ours_naming_only_its_author_is_theirs_alone_however_spelled(self):
        for attributed in (MAL, {"id": MAL}, [MAL], [{"id": MAL}]):
            with self.subTest(attributed=attributed):
                note = {"attributedTo": attributed, "to": [MAL]}
                self.assertEqual(shown_as("direct", note, ours=True), ONLY_ME)

    def test_a_level_that_is_not_a_word_falls_back_on_the_tag(self):
        tag = [{"type": "TVSeason", "href": "https://mal.example/s", "name": "A season"}]
        self.assertEqual(note_subject({"tv": {"type": ["show"]}, "tag": tag})["level"], "season")
        self.assertEqual(tv_reference({"tag": [{"type": [1]}, *tag]})[1], "A season")

    def test_keeping_a_note_with_a_tag_type_that_is_not_a_word_raises_nothing(self):
        FediRemoteActor.objects.create(id=MAL, username="mallory", host="mal.example")
        note = a_note(tag=[{"type": ["Movie"], "href": "https://mal.example/x"}])
        record_remote_activity(
            MAL, {"id": f"{note['id']}/create", "type": "Create", "actor": MAL, "object": note}
        )
        self.assertFalse(FediRemoteActivity.objects.get().about_a_title)
