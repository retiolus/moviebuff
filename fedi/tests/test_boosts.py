"""A post an account we follow passed on, written by somebody neither of us knows."""

import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase, override_settings

from fedi.models import (
    FediBoost,
    FediFollowing,
    FediRemoteActivity,
    FediRemoteActor,
    FediRemoteReview,
)
from fedi.services.boosts import forget_boost, ingest_boost
from fedi.services.remote_sync import record_remote_activity
from fedi.tasks import process_inbox_activity
from fedi.tests.fakes import A_SIGNATURE
from fedi.tests.peer_lists import CAROL as LIST_AUTHOR
from fedi.tests.peer_lists import item, list_post, work
from fedi.views import inbox
from movies.models import Movie

BOB = "https://peer.example/actors/bob"
CAROL = "https://third.example/actors/carol"
NOTE = "https://third.example/notes/7"
ANNOUNCE = "https://peer.example/act/boost-1"


def carol_note(**overrides):
    """The Note a MovieBuff server publishes for a graded viewing."""
    obj = {
        "id": NOTE,
        "type": "Note",
        "url": NOTE,
        "attributedTo": CAROL,
        "content": "Watched Gladiator (2000).",
        "movie": {"tmdb_id": 98, "imdb_id": "tt0172495"},
        "tag": [{"type": "Movie", "name": "Gladiator (2000)", "href": NOTE}],
        "rating": 4.0,
        "review": "Still holds up.",
        "published": "2026-08-10T12:00:00+00:00",
    }
    obj.update(overrides)
    return obj


def announce(object_id=NOTE, *, ap_id=ANNOUNCE, actor=BOB):
    return {
        "@context": ["https://www.w3.org/ns/activitystreams"],
        "id": ap_id,
        "type": "Announce",
        "actor": actor,
        "object": object_id,
        "published": "2026-08-11T09:00:00+00:00",
    }


def carol_actor():
    return {
        "id": CAROL,
        "type": "Person",
        "preferredUsername": "carol",
        "name": "Carol",
        "inbox": f"{CAROL}/inbox",
        "outbox": f"{CAROL}/outbox",
    }


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class BoostIngestionTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="alice", password="pwd")
        profile = self.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        self.actor = self.user.fediactor
        FediFollowing.objects.create(
            actor=self.actor, remote_actor_id=BOB, state=FediFollowing.ACCEPTED
        )
        FediRemoteActor.objects.create(
            id=BOB,
            username="bob",
            display_name="Bob",
            host="peer.example",
            is_moviebuff=True,
        )
        # Complete on purpose: an incomplete movie sends the resolver to TMDB.
        self.movie = Movie.objects.create(
            tmdb_id=98,
            imdb_id="tt0172495",
            title="Gladiator",
            overview="A general turned gladiator.",
            release_date="2000-05-01",
            tmdb_poster_path="/poster.jpg",
        )

    def take(self, activity=None, *, note=None, actor_doc=None):
        """Run the ingestion with the network answering what the test says."""
        with (
            patch(
                "fedi.services.boosts.fetch_ap_object",
                return_value=carol_note() if note is None else note,
            ),
            patch(
                "fedi.services.remote_sync.fetch_actor",
                return_value=carol_actor() if actor_doc is None else actor_doc,
            ),
        ):
            return ingest_boost(activity or announce(), BOB)

    def test_a_boosted_post_is_stored_under_whoever_wrote_it(self):
        boost = self.take()

        self.assertIsNotNone(boost)
        self.assertEqual(boost.booster_id, BOB)
        # Carol wrote it, so Carol is who it is filed under: a page of Bob's
        # films must not claim a viewing he never had.
        self.assertEqual(boost.activity.remote_actor_id, CAROL)
        self.assertEqual(boost.activity.object_id, NOTE)

    def test_the_boosted_post_is_read_from_its_own_address(self):
        with (
            patch("fedi.services.boosts.fetch_ap_object", return_value=carol_note()) as fetched,
            patch("fedi.services.remote_sync.fetch_actor", return_value=carol_actor()),
        ):
            ingest_boost(announce(), BOB)

        fetched.assert_called_once_with(NOTE)

    def test_a_boost_carrying_the_post_inline_still_fetches_it(self):
        inline = dict(carol_note(), review="Bob wrote this bit himself.")

        with (
            patch("fedi.services.boosts.fetch_ap_object", return_value=carol_note()),
            patch("fedi.services.remote_sync.fetch_actor", return_value=carol_actor()),
        ):
            ingest_boost(announce(inline), BOB)

        self.assertEqual(FediRemoteReview.objects.get().review, "Still holds up.")

    def test_the_same_boost_twice_leaves_one_row(self):
        self.take()
        self.take()

        self.assertEqual(FediBoost.objects.count(), 1)

    def test_a_post_about_nothing_we_catalogue_is_dropped(self):
        chatter = {
            "id": NOTE,
            "type": "Note",
            "attributedTo": CAROL,
            "content": "Good morning everyone.",
        }

        self.assertIsNone(self.take(note=chatter))
        self.assertFalse(FediBoost.objects.exists())
        self.assertFalse(FediRemoteActivity.objects.exists())

    def test_a_recap_or_a_list_is_kept_as_a_post_about_titles_may_be(self):
        shelf = {"id": "https://third.example/lists/1", "type": "Shelf", "name": "Noir"}
        shapes = {
            "recap": ({"recap": {"year": 2025, "href": "https://third.example/recap/k/"}}, True),
            # About a title once its titles are read here.
            "list": ({"relatedWith": [shelf]}, False),
        }
        for shape, (carried, about) in shapes.items():
            with self.subTest(shape=shape):
                FediRemoteActivity.objects.all().delete()
                note = {"id": NOTE, "type": "Note", "attributedTo": CAROL, "content": "Mine"}

                boost = self.take(note={**note, **carried})

                self.assertIsNotNone(boost)
                self.assertEqual(boost.activity.about_a_title, about)

    def test_a_boost_of_a_list_already_held_is_kept_on_the_post_held(self):
        FediRemoteActor.objects.create(
            id=LIST_AUTHOR, username="carol", host="remote.example", is_moviebuff=True
        )
        posted = list_post(author=LIST_AUTHOR, items=[item(work(1))])
        record_remote_activity(LIST_AUTHOR, posted)
        held = FediRemoteActivity.objects.get()

        boost = self.take(announce(posted["object"]["id"]), note=posted["object"])

        self.assertIsNotNone(boost)
        self.assertEqual(boost.activity, held)

    def test_a_boost_from_an_account_nobody_follows_is_dropped(self):
        FediFollowing.objects.all().delete()

        with patch("fedi.services.boosts.fetch_ap_object") as fetched:
            self.assertIsNone(ingest_boost(announce(), BOB))

        # Refused before the fetch: a stranger must not be able to make this
        # server go and pull an address of their choosing.
        fetched.assert_not_called()

    def test_a_post_signed_over_to_an_account_on_another_host_is_dropped(self):
        forged = carol_note(attributedTo="https://peer.example/actors/bob")

        self.assertIsNone(self.take(note=forged))
        self.assertFalse(FediRemoteActivity.objects.exists())

    def test_a_server_answering_with_a_different_post_is_dropped(self):
        elsewhere = carol_note(id="https://third.example/notes/999")

        self.assertIsNone(self.take(note=elsewhere))
        self.assertFalse(FediBoost.objects.exists())

    def test_a_boost_of_a_post_by_somebody_already_followed_is_dropped(self):
        FediFollowing.objects.create(
            actor=self.actor, remote_actor_id=CAROL, state=FediFollowing.ACCEPTED
        )

        self.assertIsNone(self.take())
        self.assertFalse(FediBoost.objects.exists())

    def test_a_boost_of_a_followed_author_spelled_with_a_slash_is_dropped(self):
        # Takahē writes an account with a slash on the end, and so does its Accept: the follow
        # spells it so.
        FediFollowing.objects.create(
            actor=self.actor, remote_actor_id=f"{CAROL}/", state=FediFollowing.ACCEPTED
        )

        self.assertIsNone(self.take(note=carol_note(attributedTo=f"{CAROL}/")))
        self.assertFalse(FediRemoteActivity.objects.exists())

    def test_a_boosted_post_is_filed_under_its_author_as_their_server_spells_them(self):
        boost = self.take(
            note=carol_note(attributedTo=f"{CAROL}/"),
            actor_doc={**carol_actor(), "id": f"{CAROL}/"},
        )

        self.assertEqual(boost.activity.remote_actor_id, f"{CAROL}/")
        self.assertEqual(FediRemoteReview.objects.get().remote_actor_id, f"{CAROL}/")

    def test_a_boosted_post_is_filed_under_the_account_already_held_in_the_other_spelling(self):
        FediRemoteActor.objects.create(id=f"{CAROL}/", username="carol", host="third.example")

        boost = self.take()

        self.assertEqual(boost.activity.remote_actor_id, f"{CAROL}/")
        self.assertEqual(FediRemoteActor.objects.filter(username="carol").count(), 1)

    def test_a_boost_of_a_followed_author_held_in_the_other_spelling_is_dropped(self):
        FediRemoteActor.objects.create(id=CAROL, username="carol", host="third.example")
        FediFollowing.objects.create(
            actor=self.actor, remote_actor_id=f"{CAROL}/", state=FediFollowing.ACCEPTED
        )

        self.assertIsNone(self.take(note=carol_note(attributedTo=f"{CAROL}/")))
        self.assertFalse(FediRemoteActivity.objects.exists())

    def test_a_boosted_post_goes_under_the_spelling_its_author_writes_when_both_are_held(self):
        for spelling in (CAROL, f"{CAROL}/"):
            FediRemoteActor.objects.create(id=spelling, username="carol", host="third.example")

        boost = self.take(note=carol_note(attributedTo=f"{CAROL}/"))

        self.assertEqual(boost.activity.remote_actor_id, f"{CAROL}/")
        self.assertEqual(FediRemoteReview.objects.get().remote_actor_id, f"{CAROL}/")

    def test_a_boost_of_one_of_our_own_posts_is_not_stored_as_one(self):
        local = "https://example.com/notes/1"

        with patch("fedi.services.boosts.fetch_ap_object") as fetched:
            self.assertIsNone(ingest_boost(announce(local), BOB))

        fetched.assert_not_called()

    def test_taking_a_boost_back_drops_it_and_leaves_the_post(self):
        self.take()

        self.assertTrue(forget_boost(announce(), BOB))
        self.assertFalse(FediBoost.objects.exists())
        # The post was never Bob's to withdraw.
        self.assertTrue(FediRemoteActivity.objects.filter(ap_id=NOTE).exists())

    def test_only_the_account_that_boosted_can_take_it_back(self):
        self.take()

        self.assertFalse(forget_boost(announce(), CAROL))
        self.assertEqual(FediBoost.objects.count(), 1)

    def test_a_boost_naming_nothing_is_no_boost(self):
        self.assertIsNone(ingest_boost({"type": "Announce", "actor": BOB}, BOB))
        self.assertIsNone(ingest_boost(announce(), ""))

    def test_a_post_that_cannot_be_read_is_dropped(self):
        with patch("fedi.services.boosts.fetch_ap_object", return_value=None):
            self.assertIsNone(ingest_boost(announce(), BOB))

        self.assertFalse(FediBoost.objects.exists())


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class BoostThroughTheInboxTests(BoostIngestionTests):
    """The same thing again, arriving the way it does in production."""

    def deliver(self, activity):
        request = RequestFactory().post(
            "/users/alice/inbox",
            json.dumps(activity),
            content_type=('application/ld+json; profile="https://www.w3.org/ns/activitystreams"'),
            HTTP_SIGNATURE=A_SIGNATURE,
        )
        with (
            patch("fedi.tasks.verify_http_signature") as verify,
            patch("fedi.views.process_inbox_activity.delay") as queued,
            patch("fedi.services.boosts.fetch_ap_object", return_value=carol_note()),
            patch("fedi.services.remote_sync.fetch_actor", return_value=carol_actor()),
        ):
            verify.return_value = ({"id": BOB}, f"{BOB}#main-key")
            queued.side_effect = lambda rec_id: process_inbox_activity(rec_id)
            return inbox(request, "alice")

    def test_an_announce_delivered_to_the_inbox_becomes_a_boost(self):
        response = self.deliver(announce())

        self.assertEqual(response.status_code, 202)
        boost = FediBoost.objects.get()
        self.assertEqual(boost.booster_id, BOB)
        self.assertEqual(boost.activity.remote_actor_id, CAROL)

    def test_an_undo_delivered_to_the_inbox_takes_the_boost_back(self):
        self.deliver(announce())

        response = self.deliver(
            {
                "id": f"{BOB}/undo/1",
                "type": "Undo",
                "actor": BOB,
                "object": announce(),
            }
        )

        self.assertEqual(response.status_code, 202)
        self.assertFalse(FediBoost.objects.exists())
