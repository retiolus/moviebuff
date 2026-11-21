"""A peer's entry about a series TMDB could not answer for is kept and filed once it can."""

import json
import re
from io import StringIO
from unittest.mock import patch

import requests
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.management import call_command
from django.test import RequestFactory, TestCase, override_settings

from fedi.models import FediFollowing, FediRemoteActivity, FediRemoteActor, FediRemoteReview
from fedi.services.links import page_for_address
from fedi.services.remote_list_reading import work_named_by
from fedi.services.remote_sync import file_held_entry
from fedi.services.tv import ensure_subject_from_note
from fedi.shelves import peer_shelves
from fedi.tasks import process_inbox_activity
from fedi.tests.fakes import A_SIGNATURE
from fedi.views import inbox
from tv.models import FediRemoteTvReview, TvSeason, TvShow

AP_CT = 'application/ld+json; profile="https://www.w3.org/ns/activitystreams"'
PUBLIC = "https://www.w3.org/ns/activitystreams#Public"
BOB = "https://remote.example/users/bob"
NOTE = "https://remote.example/notes/tv1"
PATH = re.compile(r"/3/tv/(\d+)(?:/season/(\d+))?")


class Tmdb:
    """TMDB as ``requests`` meets it: every call counted, and answering as it is told."""

    def __init__(self, *, trouble=None):
        self.trouble = trouble
        self.calls = []

    def __call__(self, request, **_kwargs):
        self.calls.append(request.path_url)
        if self.trouble == "refused":
            raise requests.ConnectionError(request=request)
        status, body = (self.trouble, {}) if self.trouble else (200, self.answer(request.path_url))
        response = requests.Response()
        response.status_code = status
        response.url = request.url
        response.request = request
        response._content = json.dumps(body).encode()
        return response

    @staticmethod
    def answer(path):
        show, season = PATH.match(path).groups()
        if season is None:
            return {"id": int(show), "name": "Breaking Bad", "overview": "Chemistry."}
        return {
            "name": f"Season {season}",
            "episodes": [
                {"episode_number": number, "name": f"Episode {number}"} for number in (1, 2, 3)
            ],
        }

    def asked(self):
        return patch("requests.adapters.HTTPAdapter.send", side_effect=self)


DOWN = {"refused": "refused", "500": 500, "429": 429, "401": 401}


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
    TMDB_API_KEY="SEKRETKEY",
)
class TvEntryFiledOnceTmdbAnswersTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        alice = get_user_model().objects.create_user("alice", password="pwd")
        profile = alice.userprofile
        profile.fedi_enabled = True
        profile.save()
        cls.alice = alice.fediactor
        cls.bob = FediRemoteActor.objects.create(
            id=BOB, username="bob", host="remote.example", is_moviebuff=True
        )
        FediFollowing.objects.create(
            actor=cls.alice, remote_actor_id=BOB, state=FediFollowing.ACCEPTED
        )

    def note(self, **overrides):
        return {
            "id": NOTE,
            "type": "Note",
            "attributedTo": BOB,
            "content": "Watched it.",
            "to": [PUBLIC],
            "tv": {"type": "show", "tmdb_id": 1396},
            "rating": 4.0,
            "watchState": "complete",
            **overrides,
        }

    def deliver(self, note, *, tmdb, kind="Create", queued=None):
        """Deliver ``note`` through the inbox while TMDB behaves as ``tmdb`` does."""
        activity = {
            "id": f"{note['id']}/{kind.lower()}",
            "type": kind,
            "actor": BOB,
            "object": note,
        }
        req = RequestFactory().post(
            "/users/alice/inbox",
            json.dumps(activity),
            content_type=AP_CT,
            HTTP_SIGNATURE=A_SIGNATURE,
        )
        with (
            patch("fedi.tasks.verify_http_signature", return_value=({"id": BOB}, f"{BOB}#key")),
            patch("fedi.views.process_inbox_activity.delay", side_effect=process_inbox_activity),
            tmdb.asked(),
            patch("fedi.tasks.queue_with_backoff") as queue,
            self.captureOnCommitCallbacks(execute=True),
        ):
            inbox(req, "alice")
        return queue

    def held_episode(self):
        """A show whose season 1 has its episodes, and an entry held on S01E01."""
        self.deliver(
            self.note(
                tv={"type": "episode", "tmdb_id": 1396, "season_number": 1, "episode_number": 1}
            ),
            tmdb=Tmdb(),
        )
        entry = FediRemoteTvReview.objects.get()
        self.assertEqual(entry.episode.episode_number, 1)
        return entry

    def test_an_entry_met_by_an_outage_waits_for_tmdb_however_it_failed(self):
        for name, trouble in DOWN.items():
            with self.subTest(trouble=name):
                FediRemoteActivity.objects.all().delete()
                # One note waits on one worker, and each of these is its first outage.
                cache.clear()
                queue = self.deliver(self.note(), tmdb=Tmdb(trouble=trouble))

                queue.assert_called_once()
                self.assertFalse(FediRemoteTvReview.objects.exists())
                self.assertFalse(TvShow.objects.exists())
                self.assertTrue(FediRemoteActivity.objects.exists())

    def test_it_is_filed_once_tmdb_answers(self):
        self.deliver(self.note(), tmdb=Tmdb(trouble=500))

        with Tmdb().asked():
            self.assertTrue(file_held_entry(BOB, NOTE))

        entry = FediRemoteTvReview.objects.get()
        self.assertEqual((entry.show.title, entry.rating), ("Breaking Bad", 4.0))
        self.assertEqual(FediRemoteActivity.objects.get().show, entry.show)

    def test_an_edit_during_the_outage_leaves_the_entry_it_held_where_it_was(self):
        entry = self.held_episode()

        queue = self.deliver(
            self.note(
                tv={"type": "episode", "tmdb_id": 1396, "season_number": 2, "episode_number": 3},
                rating=1.0,
            ),
            tmdb=Tmdb(trouble=500),
            kind="Update",
        )

        queue.assert_called_once()
        held = FediRemoteTvReview.objects.get()
        self.assertEqual((held.pk, held.rating), (entry.pk, 4.0))
        self.assertEqual(held.episode.season.season_number, 1)

        with Tmdb().asked():
            self.assertTrue(file_held_entry(BOB, NOTE))

        moved = FediRemoteTvReview.objects.get()
        self.assertEqual(moved.rating, 1.0)
        self.assertEqual(moved.episode.season.season_number, 2)

    def test_an_entry_on_what_is_held_is_filed_through_the_outage(self):
        entry = self.held_episode()
        # Its season no longer looks complete, so TMDB is asked about it and fails.
        TvSeason.objects.update(episode_count=99)

        queue = self.deliver(
            self.note(
                tv={"type": "episode", "tmdb_id": 1396, "season_number": 1, "episode_number": 2},
                rating=2.0,
            ),
            tmdb=Tmdb(trouble=500),
            kind="Update",
        )

        queue.assert_not_called()
        moved = FediRemoteTvReview.objects.get(pk=entry.pk)
        self.assertEqual((moved.rating, moved.episode.episode_number), (2.0, 2))

    def test_tmdb_saying_it_knows_no_such_thing_is_an_answer(self):
        queue = self.deliver(self.note(), tmdb=Tmdb(trouble=404))

        queue.assert_not_called()
        self.assertFalse(FediRemoteTvReview.objects.exists())

    def test_tmdb_saying_so_of_an_edit_drops_what_was_held(self):
        self.held_episode()

        queue = self.deliver(
            self.note(tv={"type": "show", "tmdb_id": 7777777}),
            tmdb=Tmdb(trouble=404),
            kind="Update",
        )

        queue.assert_not_called()
        self.assertFalse(FediRemoteTvReview.objects.exists())

    def test_a_page_drawing_such_a_note_neither_asks_nor_fails(self):
        tmdb = Tmdb(trouble=500)

        with tmdb.asked():
            self.assertIsNone(ensure_subject_from_note(self.note()))

        self.assertEqual(tmdb.calls, [])

    def test_a_page_that_refreshes_a_series_still_shows_what_it_holds(self):
        from tv.services.catalogue import ensure_show

        with Tmdb().asked():
            show = ensure_show(1396)
        TvShow.objects.filter(pk=show.pk).update(title="")

        with Tmdb(trouble=500).asked():
            self.assertEqual(ensure_show(1396), show)

    def test_the_backfill_files_it_past_the_retries(self):
        self.deliver(self.note(), tmdb=Tmdb(trouble=500))
        out = StringIO()

        with Tmdb().asked():
            call_command("backfill_remote_reviews", fetch=True, stdout=out)

        show = FediRemoteTvReview.objects.get().show
        self.assertEqual(FediRemoteActivity.objects.get().show, show)
        self.assertEqual(len(peer_shelves(self.bob)["watched"]), 1)
        self.assertIn("1 filed", out.getvalue())

    def test_the_backfill_counts_it_while_tmdb_still_cannot_answer(self):
        self.deliver(self.note(), tmdb=Tmdb(trouble=500))
        out = StringIO()

        with Tmdb(trouble=500).asked():
            call_command("backfill_remote_reviews", fetch=True, stdout=out)

        self.assertIn("1 waiting on TMDB", out.getvalue())
        self.assertFalse(FediRemoteTvReview.objects.exists())

    def test_a_backfill_that_may_not_fetch_touches_no_entry_it_cannot_resolve(self):
        self.held_episode()
        tv = {"type": "show", "tmdb_id": 7777777}
        self.deliver(self.note(tv=tv), tmdb=Tmdb(trouble=500), kind="Update")
        tmdb = Tmdb(trouble=500)

        with tmdb.asked():
            call_command("backfill_remote_reviews", stdout=StringIO())

        self.assertEqual(tmdb.calls, [])
        self.assertTrue(FediRemoteTvReview.objects.exists())

    def test_a_film_entry_met_by_the_outage_is_unaffected(self):
        queue = self.deliver(self.note(tv=None, movie={"tmdb_id": 1398}), tmdb=Tmdb(trouble=500))

        queue.assert_called_once()
        self.assertFalse(FediRemoteReview.objects.exists())


@override_settings(TMDB_API_KEY="SEKRETKEY", ACTIVITYPUB_DOMAIN="https://example.com")
class TvDocumentDuringAnOutageTests(TestCase):
    """Outside an entry, TMDB not answering for a series costs the look-up alone."""

    SHOW = "https://remote.example/tv/2"
    DOCUMENT = {
        "id": SHOW,
        "type": "TVShow",
        "external_resources": [{"url": "https://www.themoviedb.org/tv/1396"}],
    }

    def test_a_lists_title_counts_it_as_a_failed_try(self):
        with (
            patch("fedi.services.remote_list_reading.fetch_ap_object", return_value=self.DOCUMENT),
            Tmdb(trouble=500).asked(),
        ):
            named = work_named_by(self.SHOW, author_host="remote.example", allow_fetch=True)

        self.assertTrue(named.failed)

    def test_a_pasted_address_finds_nothing_rather_than_failing_the_page(self):
        with (
            patch("fedi.services.links.fetch_ap_object", return_value=self.DOCUMENT),
            Tmdb(trouble=500).asked(),
        ):
            self.assertIsNone(page_for_address(self.SHOW, reader=None, client_ip="1.2.3.4"))

    def test_a_pasted_catalogue_number_finds_nothing_rather_than_failing_the_page(self):
        with Tmdb(trouble=500).asked():
            self.assertIsNone(page_for_address("https://www.themoviedb.org/tv/1396", reader=None))
