"""Notes only reach us by delivery once the follow holds; strangers do not."""

import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase, override_settings

from fedi.models import FediFollowing, FediRemoteActivity, FediRemoteActor, FediRemoteReview
from fedi.services.remote_sync import record_remote_activity, sync_remote_actor
from fedi.tasks import process_inbox_activity
from fedi.tests.fakes import A_SIGNATURE
from fedi.views import inbox
from movies.models import Movie
from tv.models import FediRemoteTvReview, TvShow

ACTOR_ID = "https://remote.example/users/bob"
OTHER_ID = "https://remote.example/users/carol"
DAN_ID = "https://other.example/users/dan"
AP_CT = 'application/ld+json; profile="https://www.w3.org/ns/activitystreams"'


def note_activity(index, content="Watched a movie"):
    return {
        "id": f"https://remote.example/activities/{index}",
        "type": "Create",
        "actor": ACTOR_ID,
        "object": {
            "id": f"https://remote.example/notes/{index}",
            "type": "Note",
            "attributedTo": ACTOR_ID,
            "content": content,
        },
    }


ACTOR_DOC = {
    "id": ACTOR_ID,
    "type": "Person",
    "preferredUsername": "bob",
    "name": "Bobby",
    "summary": "<p>Watches movies</p>",
    "url": "https://remote.example/@bob",
    "outbox": "https://remote.example/users/bob/outbox",
    "icon": {"url": "https://remote.example/bob.png"},
}


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class InboundActivityTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.user = User.objects.create_user(username="alice", password="pwd")
        profile = cls.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        cls.actor = cls.user.fediactor
        FediRemoteActor.objects.create(
            id=ACTOR_ID, username="bob", host="remote.example", is_moviebuff=True
        )

    def _follow(self):
        FediFollowing.objects.create(
            actor=self.actor,
            remote_actor_id=ACTOR_ID,
            state=FediFollowing.ACCEPTED,
            follow_ap_id="https://example.com/users/alice/follows/1",
        )

    def _deliver(self, activity):
        req = RequestFactory().post(
            "/users/alice/inbox",
            json.dumps(activity),
            content_type=AP_CT,
            HTTP_SIGNATURE=A_SIGNATURE,
        )
        with (
            patch("fedi.tasks.verify_http_signature") as verify,
            patch("fedi.views.process_inbox_activity.delay") as queued,
        ):
            verify.return_value = ({"id": ACTOR_ID}, f"{ACTOR_ID}#main-key")
            queued.side_effect = lambda rec_id: process_inbox_activity(rec_id)
            return inbox(req, "alice")

    def test_a_post_from_a_followed_account_is_kept(self):
        self._follow()

        resp = self._deliver(note_activity(1))

        self.assertEqual(resp.status_code, 202)
        stored = FediRemoteActivity.objects.get()
        self.assertEqual(stored.ap_id, "https://remote.example/activities/1")
        self.assertEqual(stored.remote_actor_id, ACTOR_ID)

    def test_the_same_post_twice_leaves_one_row(self):
        self._follow()

        self._deliver(note_activity(1))
        self._deliver(note_activity(1))

        self.assertEqual(FediRemoteActivity.objects.count(), 1)

    def test_a_post_from_a_stranger_is_dropped(self):
        resp = self._deliver(note_activity(1))

        self.assertEqual(resp.status_code, 202)
        self.assertEqual(FediRemoteActivity.objects.count(), 0)

    def test_an_update_replaces_the_stored_payload(self):
        self._follow()
        self._deliver(note_activity(1, content="Watched a movie"))

        edited = note_activity(1, content="Watched a movie. Actually great.")
        edited["type"] = "Update"
        self._deliver(edited)

        stored = FediRemoteActivity.objects.get()
        self.assertEqual(stored.type, "Update")
        self.assertIn("Actually great", stored.payload["object"]["content"])

    def test_a_delete_removes_the_post(self):
        self._follow()
        self._deliver(note_activity(1))

        self._deliver(
            {
                "id": "https://remote.example/activities/1/delete",
                "type": "Delete",
                "actor": ACTOR_ID,
                "object": "https://remote.example/notes/1",
            }
        )

        self.assertEqual(FediRemoteActivity.objects.count(), 0)

    def _delete(self, note_id):
        self._deliver(
            {
                "id": f"{note_id}/delete",
                "type": "Delete",
                "actor": ACTOR_ID,
                "object": note_id,
            }
        )

    def _carol(self):
        return FediRemoteActor.objects.create(
            id=OTHER_ID, username="carol", host="remote.example", is_moviebuff=True
        )

    def test_a_delete_finds_the_post_however_its_trailing_slash_is_spelled(self):
        self._follow()
        self._deliver(note_activity(1))
        bob = FediRemoteActor.objects.get(id=ACTOR_ID)
        FediRemoteReview.objects.create(
            ap_id="https://remote.example/notes/2/",
            remote_actor=bob,
            movie=Movie.objects.create(tmdb_id=98, title="Gladiator"),
        )
        FediRemoteTvReview.objects.create(
            ap_id="https://remote.example/notes/3",
            remote_actor=bob,
            show=TvShow.objects.create(tmdb_id=1396, title="Breaking Bad"),
        )

        for note in ("notes/1/", "notes/2", "notes/3/"):
            self._delete(f"https://remote.example/{note}")

        self.assertFalse(FediRemoteActivity.objects.exists())
        self.assertFalse(FediRemoteReview.objects.exists())
        self.assertFalse(FediRemoteTvReview.objects.exists())

    def test_a_delete_finds_a_post_whose_address_was_cut_to_be_kept(self):
        self._follow()
        long_id = f"https://remote.example/notes/{'x' * 600}"
        self._deliver({**note_activity(1), "object": {**note_activity(1)["object"], "id": long_id}})
        self.assertEqual(FediRemoteActivity.objects.count(), 1)

        self._delete(long_id)

        self.assertFalse(FediRemoteActivity.objects.exists())

    def test_a_delete_from_an_author_nobody_follows_any_more_is_honoured(self):
        self._follow()
        self._deliver(note_activity(1))
        FediFollowing.objects.all().delete()

        self._delete("https://remote.example/notes/1")

        self.assertFalse(FediRemoteActivity.objects.exists())

    def test_a_delete_takes_down_only_its_senders_posts(self):
        self._carol()
        record_remote_activity(ACTOR_ID, note_activity(1))
        theirs = note_activity(2)
        theirs["actor"] = theirs["object"]["attributedTo"] = OTHER_ID
        record_remote_activity(OTHER_ID, theirs)

        self._delete("https://remote.example/notes/1")
        self._delete("https://remote.example/notes/2")

        self.assertEqual(
            list(FediRemoteActivity.objects.values_list("remote_actor_id", flat=True)),
            [OTHER_ID],
        )

    def test_a_delete_naming_somebody_elses_post_leaves_its_review(self):
        self._follow()
        movie = Movie.objects.create(tmdb_id=98, title="Gladiator")
        FediRemoteReview.objects.create(
            ap_id="https://remote.example/notes/2",
            remote_actor=self._carol(),
            movie=movie,
            rating=4.0,
        )

        self._delete("https://remote.example/notes/2")

        self.assertTrue(FediRemoteReview.objects.exists())

    def _carols_entries(self):
        """Carol's film entry and series entry, each under its own note."""
        carol = self._carol()
        film = FediRemoteReview.objects.create(
            ap_id="https://remote.example/notes/2",
            remote_actor=carol,
            movie=Movie.objects.create(tmdb_id=98, title="Gladiator"),
            rating=4.0,
        )
        series = FediRemoteTvReview.objects.create(
            ap_id="https://remote.example/notes/3",
            remote_actor=carol,
            show=TvShow.objects.create(tmdb_id=1396, title="Breaking Bad"),
            rating=4.0,
        )
        return film, series

    def _naming(self, note_id, **fields):
        activity = note_activity(9)
        activity["object"].update(id=note_id, **fields)
        return activity

    def test_a_post_naming_another_servers_note_is_not_kept(self):
        self._follow()
        dan = FediRemoteActor.objects.create(id=DAN_ID, username="dan", host="other.example")
        theirs = FediRemoteReview.objects.create(
            ap_id="https://other.example/notes/2",
            remote_actor=dan,
            movie=Movie.objects.create(tmdb_id=98, title="Gladiator"),
            rating=4.0,
        )

        self._deliver(self._naming("https://other.example/notes/2"))

        self.assertFalse(FediRemoteActivity.objects.exists())
        self.assertTrue(FediRemoteReview.objects.filter(pk=theirs.pk).exists())

    def test_a_post_attributed_to_somebody_else_is_not_kept(self):
        self._follow()
        self._carol()

        for attributed in (OTHER_ID, {"id": OTHER_ID}, [OTHER_ID]):
            with self.subTest(attributed=attributed):
                self._deliver(
                    self._naming("https://remote.example/notes/9", attributedTo=attributed)
                )
                self.assertFalse(FediRemoteActivity.objects.exists())

    def test_a_post_naming_anothers_note_leaves_their_entries_alone(self):
        self._follow()
        film, series = self._carols_entries()

        self._deliver(self._naming(film.ap_id, rating=0.5, movie={"tmdb_id": 98}))
        self._deliver(self._naming(film.ap_id))
        self._deliver(self._naming(series.ap_id, rating=0.5, tv={"type": "show", "tmdb_id": 1396}))
        self._deliver(self._naming(series.ap_id, tv={}))

        film.refresh_from_db()
        series.refresh_from_db()
        self.assertEqual((film.remote_actor_id, film.rating), (OTHER_ID, 4.0))
        self.assertEqual((series.remote_actor_id, series.rating), (OTHER_ID, 4.0))

    def test_an_outbox_entry_naming_anothers_note_leaves_their_entries_alone(self):
        film, series = self._carols_entries()
        entries = [
            self._naming(film.ap_id),
            {**self._naming(series.ap_id, tv={}), "id": "https://remote.example/activities/10"},
        ]

        with (
            patch("fedi.services.remote_sync.fetch_actor", return_value=ACTOR_DOC),
            patch("fedi.services.remote_sync.is_moviebuff_actor", return_value=True),
            patch("fedi.services.remote_sync.is_catalogue_actor", return_value=False),
            patch("fedi.services.remote_sync.collection_pages", return_value=iter([(entries, "")])),
        ):
            sync_remote_actor(ACTOR_ID)

        self.assertTrue(FediRemoteReview.objects.filter(pk=film.pk).exists())
        self.assertTrue(FediRemoteTvReview.objects.filter(pk=series.pk).exists())

    def test_record_ignores_an_activity_without_a_note(self):
        self.assertIsNone(
            record_remote_activity(ACTOR_ID, {"id": "https://remote.example/a/1", "type": "Like"})
        )
