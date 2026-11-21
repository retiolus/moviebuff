"""A peer's document that cannot be read for now leaves its entry's filing open."""

import json
import socket
from unittest.mock import patch

import requests
from django.core.cache import cache
from django.test import TestCase, override_settings

from fedi.models import FediRemoteActivity, FediRemoteActor, FediRemoteReview
from fedi.services.remote_sync import _store, file_held_entry
from fedi.tasks import file_held_entry_task
from fedi.tests.fakes import A_PUBLIC_ADDRESS, resolving_publicly, streamed_answer
from fedi.utils import PeerUnavailable, checked_addresses, fetch_ap_object
from tv.models import FediRemoteTvReview, TvShow

AP = "https://www.w3.org/ns/activitystreams#Public"
BOB = "https://neodb.example/users/bob"
NOTE = "https://neodb.example/notes/1"
WORK = "https://neodb.example/movie/stalker"
SERIES = "https://neodb.example/tv/bad"
DOCUMENT = {
    "id": WORK,
    "type": "Movie",
    "external_resources": [{"url": "https://www.themoviedb.org/movie/1398"}],
}
SERIES_DOCUMENT = {
    "id": SERIES,
    "type": "TVShow",
    "external_resources": [{"url": "https://www.themoviedb.org/tv/1396"}],
}
STALKER = {"id": 1398, "title": "Stalker", "overview": "The Zone."}
DOWN = PeerUnavailable("HTTP 503")
TMDB_DOWN = requests.ConnectionError("down")


def reading(*answers):
    """``fetch_ap_object`` giving ``answers`` in turn, and the last one for good."""
    left = list(answers)

    def read(_url, *, raise_unavailable=False, signer=None, named_from=""):
        answer = left.pop(0) if len(left) > 1 else left[0]
        if answer is DOWN:
            if raise_unavailable:
                raise DOWN
            return None
        return answer

    return read


def answering(status):
    answer = streamed_answer(b"{}")
    answer.status_code = status
    return answer


RESOLVED = [(socket.AF_INET, None, None, "", (A_PUBLIC_ADDRESS, 443))]
RESOLVER_FAILING = socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")
NO_SUCH_NAME = socket.gaierror(socket.EAI_NONAME, "Name or service not known")


def resolving(*answers):
    """``getaddrinfo`` giving ``answers`` in turn, and the last one for good."""
    left = list(answers)

    def resolve(*_args, **_kwargs):
        answer = left.pop(0) if len(left) > 1 else left[0]
        if isinstance(answer, Exception):
            raise answer
        return answer

    return patch("fedi.utils.socket.getaddrinfo", side_effect=resolve)


def the_document(body):
    """Answers to as many dials as a test makes, each a fresh stream of ``body``."""
    return patch(
        "fedi.utils.dialling.get",
        side_effect=lambda *_a, **_k: streamed_answer(json.dumps(body).encode()),
    )


class FetchSayingWhatKindOfFailureTests(TestCase):
    URL = "https://peer.example/movie/1"

    def asked(self, **answer):
        # Each case is its own server's first failure: one answer holds its host off.
        cache.clear()
        with resolving_publicly(), patch("fedi.utils.dialling.get", **answer):
            return fetch_ap_object(self.URL, raise_unavailable=True)

    def test_a_server_that_cannot_answer_for_now_says_so(self):
        for status in (408, 425, 429, 500, 502, 503, 504, 522, 530):
            with self.subTest(status=status), self.assertRaises(PeerUnavailable):
                self.asked(return_value=answering(status))
        for trouble in (requests.ConnectionError("no"), requests.Timeout("slow"), OSError("reset")):
            with self.subTest(trouble=trouble), self.assertRaises(PeerUnavailable):
                self.asked(side_effect=trouble)

    def test_a_resolver_that_cannot_say_for_now_says_so(self):
        with resolving(RESOLVER_FAILING), self.assertRaises(PeerUnavailable):
            fetch_ap_object(self.URL, raise_unavailable=True)

    def test_a_resolver_failing_on_a_redirect_hop_says_so(self):
        moved = streamed_answer(b"")
        moved.status_code = 301
        moved.headers["Location"] = "/movie/1/"
        with (
            resolving(RESOLVED, RESOLVER_FAILING),
            patch("fedi.utils.dialling.get", return_value=moved),
            self.assertRaises(PeerUnavailable),
        ):
            fetch_ap_object(self.URL, raise_unavailable=True)

    def test_a_name_that_does_not_exist_is_an_answer(self):
        with resolving(NO_SUCH_NAME):
            self.assertIsNone(fetch_ap_object(self.URL, raise_unavailable=True))

    def test_nobody_else_hears_of_the_resolver(self):
        with resolving(RESOLVER_FAILING):
            self.assertIsNone(fetch_ap_object(self.URL))
            self.assertEqual(checked_addresses(self.URL), [])

    def test_a_server_that_answered_has_said_all_it_will(self):
        for status in (401, 403, 404, 410):
            with self.subTest(status=status):
                self.assertIsNone(self.asked(return_value=answering(status)))
        self.assertIsNone(self.asked(return_value=streamed_answer(b"not json")))
        self.assertIsNone(self.asked(side_effect=requests.TooManyRedirects("round")))

    def test_an_address_it_would_never_dial_is_not_a_failure_for_now(self):
        self.assertIsNone(fetch_ap_object("http://peer.example/x", raise_unavailable=True))

    def test_nobody_else_is_told_any_differently(self):
        with resolving_publicly(), patch("fedi.utils.dialling.get", return_value=answering(503)):
            self.assertIsNone(fetch_ap_object(self.URL))


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class EntryWaitsOnADocumentTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.bob = FediRemoteActor.objects.create(
            id=BOB, username="bob", host="neodb.example", is_moviebuff=True
        )

    def note(self, *, href=WORK, kind="Movie", **overrides):
        return {
            "id": NOTE,
            "type": "Note",
            "attributedTo": BOB,
            "to": [AP],
            "tag": [{"type": kind, "href": href, "name": "It"}],
            "rating": 4.0,
            **overrides,
        }

    def store(self, note, *, document, film="movies", verb="Create", tmdb=STALKER):
        """Store ``note`` while the document reads as ``document`` says."""
        with (
            patch(f"fedi.services.{film}.fetch_ap_object", side_effect=reading(document)),
            patch("fedi.services.movies.TMDbConnector") as connector,
            patch("tv.services.catalogue.TMDbConnector"),
            patch("fedi.tasks.queue_with_backoff") as queue,
            self.captureOnCommitCallbacks(execute=True),
        ):
            connector.return_value.get_movie_details.side_effect = (
                tmdb if isinstance(tmdb, Exception) else None
            )
            connector.return_value.get_movie_details.return_value = tmdb
            _store(
                self.bob,
                f"{NOTE}/{verb.lower()}",
                {"id": f"{NOTE}/{verb.lower()}", "type": verb, "actor": BOB, "object": note},
            )
        return queue

    def test_a_document_failing_at_first_sight_leaves_the_filing_open(self):
        queue = self.store(self.note(), document=DOWN)

        queue.assert_called_once()
        self.assertFalse(FediRemoteReview.objects.exists())
        self.assertTrue(FediRemoteActivity.objects.exists())

        with (
            patch("fedi.services.movies.fetch_ap_object", return_value=DOCUMENT),
            patch("fedi.services.movies.TMDbConnector") as connector,
        ):
            connector.return_value.get_movie_details.return_value = STALKER
            self.assertTrue(file_held_entry(BOB, NOTE))

        self.assertEqual(FediRemoteReview.objects.get().movie.title, "Stalker")
        self.assertEqual(FediRemoteActivity.objects.get().movie.title, "Stalker")

    def test_a_document_that_answers_it_is_not_there_is_final(self):
        queue = self.store(self.note(), document=None)

        queue.assert_not_called()
        self.assertFalse(FediRemoteReview.objects.exists())

    def test_an_edit_whose_document_cannot_be_read_leaves_what_was_held(self):
        self.store(self.note(), document=DOCUMENT)
        film = FediRemoteReview.objects.get().movie
        elsewhere = "https://neodb.example/movie/other"

        queue = self.store(self.note(href=elsewhere, rating=1.0), document=DOWN, verb="Update")

        queue.assert_called_once()
        held = FediRemoteReview.objects.get()
        self.assertEqual((held.movie, held.rating), (film, 4.0))

    def test_a_hiccup_on_a_retry_does_not_end_the_chain(self):
        """TMDB down for two calls, the document failing on the read between them."""
        reads = reading(DOCUMENT, DOWN, DOCUMENT)
        tmdb = [TMDB_DOWN, TMDB_DOWN, STALKER, STALKER]
        with (
            patch("fedi.services.movies.fetch_ap_object", side_effect=reads),
            patch("fedi.services.movies.TMDbConnector") as connector,
            self.captureOnCommitCallbacks(execute=True),
        ):
            connector.return_value.get_movie_details.side_effect = tmdb
            _store(
                self.bob,
                f"{NOTE}/create",
                {"id": f"{NOTE}/create", "type": "Create", "actor": BOB, "object": self.note()},
            )

        self.assertEqual(FediRemoteReview.objects.get().movie.title, "Stalker")
        self.assertEqual(FediRemoteActivity.objects.get().movie.title, "Stalker")

    def stored(self, note, *, verb="Create"):
        _store(
            self.bob,
            f"{NOTE}/{verb.lower()}",
            {"id": f"{NOTE}/{verb.lower()}", "type": verb, "actor": BOB, "object": note},
        )

    def test_a_resolver_hiccup_on_a_retry_does_not_end_the_chain(self):
        with (
            # A retry waits its turn in production; run inline, none has passed.
            patch("fedi.services.host_budget.HOLD_SECONDS", 0),
            resolving(RESOLVED, RESOLVER_FAILING, RESOLVED),
            the_document(DOCUMENT),
            patch("fedi.services.movies.TMDbConnector") as connector,
            self.captureOnCommitCallbacks(execute=True),
        ):
            connector.return_value.get_movie_details.side_effect = [
                TMDB_DOWN,
                STALKER,
                STALKER,
            ]
            self.stored(self.note())

        self.assertEqual(FediRemoteReview.objects.get().movie.title, "Stalker")
        self.assertEqual(FediRemoteActivity.objects.get().movie.title, "Stalker")

    def test_a_resolver_failing_at_first_sight_leaves_the_filing_open(self):
        with (
            resolving(RESOLVER_FAILING),
            patch("fedi.tasks.queue_with_backoff") as queue,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.stored(self.note())

        queue.assert_called_once()
        self.assertFalse(FediRemoteReview.objects.exists())

    def test_a_resolver_failing_on_an_edit_leaves_what_was_held(self):
        self.store(self.note(), document=DOCUMENT)
        film = FediRemoteReview.objects.get().movie
        elsewhere = "https://neodb.example/movie/other"

        with (
            resolving(RESOLVER_FAILING),
            patch("fedi.tasks.queue_with_backoff") as queue,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.stored(self.note(href=elsewhere, rating=1.0), verb="Update")

        queue.assert_called_once()
        held = FediRemoteReview.objects.get()
        self.assertEqual((held.movie, held.rating), (film, 4.0))

    def test_a_resolver_failing_on_an_edit_of_a_tv_entry_leaves_what_was_held(self):
        show = TvShow.objects.create(tmdb_id=1396, title="Breaking Bad")
        note = self.note(href=SERIES, kind="TVShow", watchState="complete")
        self.store(note, document=SERIES_DOCUMENT, film="tv")
        edited = {
            **note,
            "tag": [{"type": "TVShow", "href": f"{SERIES}-2", "name": "It"}],
            "rating": 1.0,
        }

        with (
            resolving(RESOLVER_FAILING),
            patch("fedi.tasks.queue_with_backoff") as queue,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.stored(edited, verb="Update")

        queue.assert_called_once()
        self.assertEqual(FediRemoteTvReview.objects.get().show, show)
        self.assertEqual(FediRemoteTvReview.objects.get().rating, 4.0)

    def test_a_name_that_does_not_exist_ends_the_filing(self):
        with (
            resolving(NO_SUCH_NAME),
            patch("fedi.tasks.queue_with_backoff") as queue,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.stored(self.note())

        queue.assert_not_called()
        self.assertFalse(FediRemoteReview.objects.exists())

    def test_a_document_down_past_every_retry_gives_up_and_says_so(self):
        FediRemoteActivity.objects.create(
            remote_actor=self.bob,
            ap_id=f"{NOTE}/create",
            type="Create",
            payload={"id": f"{NOTE}/create", "type": "Create", "object": self.note()},
        )
        with (
            patch("fedi.services.movies.fetch_ap_object", side_effect=reading(DOWN)),
            self.assertLogs("fedi", level="INFO") as noted,
        ):
            file_held_entry_task.apply(args=[BOB, NOTE])

        self.assertTrue(any("remote.entry.unfiled" in line for line in noted.output))
        self.assertFalse(FediRemoteReview.objects.exists())

    def test_a_tv_entry_waits_on_its_document_the_same_way(self):
        note = self.note(href=SERIES, kind="TVShow", watchState="complete")

        queue = self.store(note, document=DOWN, film="tv")

        queue.assert_called_once()
        self.assertFalse(FediRemoteTvReview.objects.exists())

        show = TvShow.objects.create(tmdb_id=1396, title="Breaking Bad")
        with patch("fedi.services.tv.fetch_ap_object", return_value=SERIES_DOCUMENT):
            self.assertTrue(file_held_entry(BOB, NOTE))

        self.assertEqual(FediRemoteTvReview.objects.get().show, show)

    def test_an_edit_of_a_tv_entry_whose_document_cannot_be_read_leaves_what_was_held(self):
        show = TvShow.objects.create(tmdb_id=1396, title="Breaking Bad")
        note = self.note(href=SERIES, kind="TVShow", watchState="complete")
        self.store(note, document=SERIES_DOCUMENT, film="tv")
        self.assertEqual(FediRemoteTvReview.objects.get().show, show)
        edited = {
            **note,
            "tag": [{"type": "TVShow", "href": f"{SERIES}-2", "name": "It"}],
            "rating": 1.0,
        }

        queue = self.store(edited, document=DOWN, film="tv", verb="Update")

        queue.assert_called_once()
        self.assertEqual(FediRemoteTvReview.objects.get().rating, 4.0)
