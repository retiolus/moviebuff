"""One account of another server suspended or limited, and one of its posts removed."""

import json
import uuid
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from fedi.actors.services import create_following
from fedi.answers import writer_of
from fedi.circle import circle_on
from fedi.list_cards import readable_peer_lists
from fedi.models import (
    FediBoost,
    FediFollower,
    FediFollowing,
    FediLike,
    FediRemoteActivity,
    FediRemoteActor,
    FediRemoteList,
    FediRemoteReview,
    FediRemoteState,
    FediReply,
)
from fedi.selectors import flatten_thread, posts_held, reactions_for
from fedi.services import refresher
from fedi.services.accounts import LIMIT, SUSPEND, block_account, purge_account, remove_post
from fedi.services.boosts import ingest_boost
from fedi.services.peer_reactions import record_reaction
from fedi.services.remote_sync import _store, record_remote_activity, sync_remote_actor
from fedi.services.replies import ingest_reply, keep_answer_in_thread
from fedi.tasks import asks_first, send_follow, send_to_actor
from fedi.views import inbox
from movies.selectors import federated_rating, federated_reviews
from movies.tests.test_logging import complete_movie
from notifications.selectors import unread_count
from notifications.tests.harness import AP_CT, a_member, a_peer, a_post, deliver
from tv.models import FediRemoteTvReview, TvEpisode, TvSeason, TvShow
from tv.selectors import remote_rating
from users.selectors import accounts_named

# Four accounts of one server nobody keeps away: what is kept is the account.
EVE = "https://fine.example/users/eve"
FRANK = "https://fine.example/users/frank"
GRACE = "https://fine.example/users/grace"
HAL = "https://fine.example/users/hal"
PUBLIC = "https://www.w3.org/ns/activitystreams#Public"


def about_a_film():
    return [{"type": "Movie", "name": "Gladiator (2000)", "href": "https://example.com/movies/1"}]


def a_note(author, **fields):
    note_id = f"https://fine.example/notes/{uuid.uuid4()}"
    return {
        "id": note_id,
        "type": "Note",
        "content": "…",
        "attributedTo": author,
        "to": [PUBLIC],
        "tag": about_a_film(),
        **fields,
    }


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class AccountBlockTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.alice = a_member("alice")
        cls.actor = cls.alice.fediactor
        for actor_id in (EVE, FRANK, GRACE, HAL):
            FediRemoteActor.objects.create(
                id=actor_id,
                username=actor_id.rsplit("/", 1)[1],
                host="fine.example",
                is_moviebuff=True,
            )

    def kept(self, actor_id, severity):
        with self.captureOnCommitCallbacks(execute=True):
            return block_account(actor_id=actor_id, severity=severity)

    def removed(self, note_id, author_id):
        return remove_post(note_id=note_id, author_id=author_id)

    def from_a_peer(self, actor_id) -> FediRemoteActivity:
        note = a_note(actor_id)
        activity_id = f"https://fine.example/act/{uuid.uuid4()}"
        return FediRemoteActivity.objects.create(
            remote_actor_id=actor_id,
            ap_id=activity_id,
            type="Create",
            payload={"id": activity_id, "type": "Create", "actor": actor_id, "object": note},
        )

    def answer(self, author, note_id, said, *, under=None):
        ap_id = f"https://fine.example/replies/{uuid.uuid4()}"
        return FediReply.objects.create(
            parent_note_id=note_id,
            parent_reply=under,
            depth=(under.depth + 1) if under else 1,
            ap_id=ap_id,
            author_actor_id=author,
            author_display_name=author.rsplit("/", 1)[1],
            author_username=author.rsplit("/", 1)[1],
            content_html=f"<p>{said}</p>",
            published=timezone.now(),
            audience="public",
            raw={"id": ap_id, "type": "Note", "attributedTo": author, "to": [PUBLIC]},
        )

    @staticmethod
    def marker(post):
        return f'data-item-key="{post.object_id}"'

    # --- what is read ---------------------------------------------------------

    def test_a_suspended_account_is_on_no_feed_and_a_limited_one_off_the_wide_one(self):
        FediFollowing.objects.create(
            actor=self.actor, remote_actor_id=FRANK, state=FediFollowing.ACCEPTED
        )
        eve, frank, grace = (self.from_a_peer(a) for a in (EVE, FRANK, GRACE))
        self.kept(EVE, SUSPEND)
        self.kept(FRANK, LIMIT)
        self.client.force_login(self.alice)

        network = self.client.get(reverse("network_timeline")).content.decode()
        subscribed = self.client.get(reverse("subscribed_timeline")).content.decode()

        self.assertNotIn(self.marker(eve), network)
        self.assertNotIn(self.marker(frank), network)
        self.assertIn(self.marker(grace), network)
        self.assertIn(self.marker(frank), subscribed)

    def test_a_suspended_account_has_no_page_and_neither_have_its_posts_or_lists(self):
        post = self.from_a_peer(EVE)
        kept_list = FediRemoteList.objects.create(
            remote_actor_id=EVE,
            note_id="https://fine.example/notes/list",
            list_id="https://fine.example/lists/1",
            href="https://fine.example/lists/1",
            audience="public",
            published=timezone.now(),
            updated=timezone.now(),
        )
        self.kept(EVE, SUSPEND)

        for page in (
            reverse("remote_profile", args=["fine.example", "eve"]),
            reverse("remote_note", args=[post.pk]),
            reverse("remote_list", args=["fine.example", "eve", kept_list.pk]),
        ):
            with self.subTest(page=page):
                self.assertEqual(self.client.get(page).status_code, 404)
        self.assertFalse(readable_peer_lists(EVE, None).exists())
        self.assertEqual(posts_held([post.object_id], reader=None), {})

    def test_a_limited_account_s_profile_says_it_is_limited(self):
        self.kept(FRANK, LIMIT)

        page = self.client.get(reverse("remote_profile", args=["fine.example", "frank"]))

        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "moderators limit this account")

    def test_answers_of_a_suspended_account_are_read_by_nobody_and_a_limited_one_s_by_followers(
        self,
    ):
        note_id = a_post(self.alice)
        for author in (EVE, FRANK, GRACE):
            self.answer(author, note_id, "hm")
        self.kept(EVE, SUSPEND)
        self.kept(FRANK, LIMIT)

        def authors():
            return set(
                FediReply.objects.readable_by(self.actor).values_list("author_actor_id", flat=True)
            )

        self.assertEqual(authors(), {GRACE})
        FediFollowing.objects.create(
            actor=self.actor, remote_actor_id=FRANK, state=FediFollowing.ACCEPTED
        )
        self.assertEqual(authors(), {FRANK, GRACE})

    def test_a_suspended_account_s_reactions_are_not_counted(self):
        note_id = a_post(self.alice)
        for actor_id in (EVE, GRACE):
            FediLike.objects.create(
                parent_note_id=note_id, ap_id=f"{actor_id}/likes/1", actor_id=actor_id
            )
        self.kept(EVE, SUSPEND)

        self.assertEqual(reactions_for([note_id])[note_id]["likes"], 1)

    def test_what_a_suspended_account_raised_is_not_shown(self):
        note_id = a_post(self.alice)
        deliver(
            {"id": f"{EVE}/likes/1", "type": "Like", "actor": EVE, "object": note_id},
            to="alice",
            signed_by=a_peer(EVE),
        )
        self.assertEqual(unread_count(self.alice), 1)

        self.kept(EVE, SUSPEND)

        self.assertEqual(unread_count(self.alice), 0)

    def test_a_suspended_or_limited_account_s_grades_are_out_of_the_figures(self):
        movie = complete_movie()
        show = TvShow.objects.create(tmdb_id=2, title="Severance")
        for actor_id, grade in ((EVE, 1.0), (FRANK, 1.0), (GRACE, 5.0)):
            FediRemoteReview.objects.create(
                ap_id=f"{actor_id}/notes/film",
                remote_actor_id=actor_id,
                movie=movie,
                rating=grade,
                audience="public",
            )
            FediRemoteTvReview.objects.create(
                ap_id=f"{actor_id}/notes/tv",
                remote_actor_id=actor_id,
                show=show,
                rating=grade,
                audience="public",
            )
        self.kept(EVE, SUSPEND)
        self.kept(FRANK, LIMIT)

        self.assertEqual(federated_rating(movie), (5.0, 1))
        self.assertEqual(remote_rating(show)[0], 5.0)

    def test_a_suspended_account_is_not_found_by_a_search(self):
        self.client.force_login(self.alice)
        for actor_id in (EVE, GRACE):
            self.answer(actor_id, "https://example.com/notes/1", "hm")
        self.kept(EVE, SUSPEND)

        search = reverse("search")
        self.assertNotContains(self.client.get(search, {"q": "@eve"}), "@eve@fine.example")
        self.assertContains(self.client.get(search, {"q": "@grace"}), "@grace@fine.example")
        self.assertEqual(accounts_named("eve"), [])
        self.assertEqual([found["name"] for found in accounts_named("grace")], ["grace"])

    # --- a post removed -------------------------------------------------------

    def test_a_removed_post_is_off_the_feeds_and_has_no_page(self):
        removed, kept = self.from_a_peer(GRACE), self.from_a_peer(GRACE)
        self.removed(removed.object_id, GRACE)
        self.client.force_login(self.alice)

        network = self.client.get(reverse("network_timeline")).content.decode()

        self.assertNotIn(self.marker(removed), network)
        self.assertIn(self.marker(kept), network)
        self.assertEqual(
            self.client.get(reverse("remote_note", args=[removed.pk])).status_code, 404
        )
        self.assertEqual(posts_held([removed.object_id], reader=None), {})

    def test_a_review_read_off_a_removed_post_is_off_the_title_s_page_and_figures(self):
        movie = complete_movie()
        show = TvShow.objects.create(tmdb_id=2, title="Severance")
        removed_note = "https://fine.example/notes/removed"
        for actor_id, ap_id, grade in ((GRACE, removed_note, 1.0), (HAL, f"{HAL}/n", 5.0)):
            # Kept as minted: NeoDB's addresses end in a slash.
            FediRemoteReview.objects.create(
                ap_id=f"{ap_id}/",
                remote_actor_id=actor_id,
                movie=movie,
                rating=grade,
                review="said",
                audience="public",
            )
            FediRemoteTvReview.objects.create(
                ap_id=f"{ap_id}/",
                remote_actor_id=actor_id,
                show=show,
                rating=grade,
                audience="public",
            )
        self.removed(removed_note, GRACE)

        self.assertEqual(federated_rating(movie), (5.0, 1))
        self.assertEqual(remote_rating(show)[0], 5.0)
        self.assertEqual(
            [review.remote_actor_id for review in federated_reviews(movie, viewer=None)], [HAL]
        )

    def test_a_removed_answer_keeps_its_place_in_its_thread_said_to_be_removed(self):
        note_id = a_post(self.alice)
        removed = self.answer(GRACE, note_id, "unkind words")
        self.answer(HAL, note_id, "still here", under=removed)
        self.removed(removed.ap_id, GRACE)

        page = self.client.get(note_id.removeprefix("https://example.com"))

        self.assertContains(page, "This answer was removed by this server's moderators.")
        self.assertNotContains(page, "unkind words")
        self.assertNotContains(page, "@grace@fine.example")
        self.assertContains(page, "still here")
        # The answer under it is drawn under it, not at the top of the thread.
        self.assertContains(page, "activity-reply is-nested", count=1)

    def test_a_removed_answer_is_read_nowhere_else(self):
        note_id = a_post(self.alice)
        removed = self.answer(GRACE, note_id, "unkind words")
        self.removed(removed.ap_id, GRACE)

        self.assertFalse(FediReply.objects.readable_by(None).exists())
        self.assertTrue(FediReply.objects.readable_by(None, removed_too=True).exists())

    def test_a_notification_for_a_removed_answer_is_not_shown(self):
        note_id = a_post(self.alice)
        answer = a_note(GRACE, inReplyTo=note_id)
        answer.pop("tag")
        deliver(
            {"id": f"{answer['id']}/activity", "type": "Create", "actor": GRACE, "object": answer},
            to="alice",
            signed_by=a_peer(GRACE),
        )
        self.assertEqual(unread_count(self.alice), 1)

        self.removed(answer["id"], GRACE)

        self.assertEqual(unread_count(self.alice), 0)

    # --- what comes in --------------------------------------------------------

    def test_a_suspended_account_s_delivery_is_dropped_once_its_signer_is_known(self):
        note_id = a_post(self.alice)
        self.kept(EVE, SUSPEND)

        for activity in (
            {"id": f"{EVE}/likes/1", "type": "Like", "actor": EVE, "object": note_id},
            {
                "id": f"{EVE}/follows/1",
                "type": "Follow",
                "actor": EVE,
                "object": self.actor.actor_id,
            },
        ):
            deliver(activity, to="alice", signed_by=a_peer(EVE))

        self.assertFalse(FediLike.objects.exists())
        self.assertFalse(FediFollower.objects.exists())

    def test_a_delivery_signed_by_a_key_named_after_a_suspended_account_is_refused(self):
        self.kept(EVE, SUSPEND)
        request = RequestFactory().post(
            "/users/alice/inbox",
            json.dumps({"id": f"{EVE}/likes/1", "type": "Like", "actor": EVE, "object": "x"}),
            content_type=AP_CT,
            HTTP_SIGNATURE=f'keyId="{EVE}#main-key",signature="c2ln"',
        )

        with patch("fedi.views.process_inbox_activity.delay") as queued:
            response = inbox(request, "alice")

        self.assertEqual(response.status_code, 403)
        queued.assert_not_called()

    def test_nothing_of_a_suspended_account_is_stored_from_a_read(self):
        note_id = a_post(self.alice)
        eve = FediRemoteActor.objects.get(id=EVE)
        post = a_note(EVE)
        answer = a_note(EVE, inReplyTo=note_id)
        self.kept(EVE, SUSPEND)

        with (
            patch("fedi.services.remote_sync.fetch_actor") as fetched,
            patch("fedi.answers.fetch_actor") as fetched_for_a_thread,
        ):
            self.assertEqual(sync_remote_actor(EVE)["stored"], 0)
            self.assertFalse(
                _store(eve, f"{post['id']}/activity", {"type": "Create", "object": post})
            )
            self.assertIsNone(
                record_remote_activity(
                    EVE, {"id": f"{post['id']}/a", "type": "Create", "actor": EVE, "object": post}
                )
            )
            self.assertIsNone(keep_answer_in_thread(eve, answer))
            self.assertIsNone(ingest_reply(answer, author=a_peer(EVE)))
            self.assertIsNone(writer_of(EVE))
            self.assertFalse(
                record_reaction({"id": f"{EVE}/likes/1", "type": "Like", "object": note_id}, EVE)
            )
        fetched.assert_not_called()
        fetched_for_a_thread.assert_not_called()
        self.assertFalse(FediRemoteActivity.objects.exists())
        self.assertFalse(FediReply.objects.exists())
        self.assertFalse(FediLike.objects.exists())

    def test_a_suspended_account_found_by_visiting_its_profile_is_not_kept(self):
        zed = "https://fine.example/users/zed"
        self.kept(zed, SUSPEND)
        self.client.force_login(get_user_model().objects.create_user(username="looking"))

        with patch("fedi.views.discover_actor", return_value=(zed, a_peer(zed, "zed"), "", "")):
            response = self.client.get(reverse("remote_profile", args=["fine.example", "zed"]))

        self.assertEqual(response.status_code, 404)
        self.assertFalse(FediRemoteActor.objects.filter(id=zed).exists())

    def test_a_suspended_account_s_post_boosted_by_a_followed_one_is_not_kept(self):
        FediFollowing.objects.create(
            actor=self.actor, remote_actor_id=GRACE, state=FediFollowing.ACCEPTED
        )
        post = a_note(EVE)
        self.kept(EVE, SUSPEND)

        with patch("fedi.services.boosts.fetch_ap_object", return_value=post):
            boost = ingest_boost(
                {"id": f"{GRACE}/boosts/1", "type": "Announce", "object": post["id"]}, GRACE
            )

        self.assertIsNone(boost)
        self.assertFalse(FediBoost.objects.exists())
        self.assertFalse(FediRemoteActivity.objects.exists())

    def test_a_follow_from_a_limited_account_is_a_request(self):
        self.kept(FRANK, LIMIT)

        self.assertTrue(
            asks_first(self.actor, FediFollower(actor=self.actor, remote_actor_id=FRANK))
        )
        self.assertFalse(
            asks_first(self.actor, FediFollower(actor=self.actor, remote_actor_id=GRACE))
        )

    # --- what goes out --------------------------------------------------------

    def test_nobody_here_may_follow_a_suspended_account(self):
        self.kept(EVE, SUSPEND)
        self.client.force_login(self.alice)

        self.assertIsNone(create_following(self.actor, EVE))
        response = self.client.post(reverse("follow_remote", args=["fine.example", "eve"]))

        self.assertEqual(response.status_code, 404)
        self.assertFalse(FediFollowing.objects.exists())

    @patch("fedi.tasks.post_activity", return_value=SimpleNamespace(status_code=202))
    @patch("fedi.tasks.fetch_actor", return_value={"inbox": f"{EVE}/inbox"})
    def test_nothing_a_member_does_is_sent_to_a_suspended_account(self, fetched, posted):
        self.kept(EVE, SUSPEND)
        following = FediFollowing.objects.create(
            actor=self.actor, remote_actor_id=EVE, follow_ap_id=f"{self.actor.actor_id}/f/1"
        )

        self.assertFalse(send_follow(following.id))
        self.assertFalse(send_to_actor.run(self.actor.id, EVE, {"type": "Like"}))
        fetched.assert_not_called()
        posted.assert_not_called()

        # A report passed on by this server is for the moderators of its server.
        self.assertTrue(send_to_actor.run(None, EVE, {"type": "Flag"}))
        posted.assert_called_once()

    # --- what a purge and a refresh leave behind -------------------------------

    def test_purging_an_account_forgets_the_refresh_state_of_it_and_of_its_answers(self):
        note_id = a_post(self.alice)
        answer = self.answer(EVE, note_id, "unkind words")
        for ap_id, kind in ((answer.ap_id, FediRemoteState.REPLY), (EVE, FediRemoteState.ACTOR)):
            FediRemoteState.objects.create(ap_id=ap_id, kind=kind, host="fine.example")
        kept = FediRemoteState.objects.create(
            ap_id=GRACE, kind=FediRemoteState.ACTOR, host="fine.example"
        )
        self.kept(EVE, SUSPEND)

        self.assertTrue(purge_account(EVE))

        self.assertEqual(list(FediRemoteState.objects.all()), [kept])

    def test_a_withdrawn_answer_a_suspended_account_and_its_lists_are_not_asked_for_again(self):
        note_id = a_post(self.alice)
        withdrawn = self.answer(GRACE, note_id, "taken back")
        withdrawn.deleted_at = timezone.now()
        withdrawn.save(update_fields=["deleted_at"])
        suspended = self.answer(EVE, note_id, "unkind words")
        FediRemoteList.objects.create(
            remote_actor_id=EVE,
            note_id="https://fine.example/notes/list",
            list_id="https://fine.example/lists/1",
            href="https://fine.example/lists/1",
            audience="public",
            published=timezone.now(),
            updated=timezone.now(),
        )
        self.kept(EVE, SUSPEND)
        asked = {
            "reply of a withdrawn answer": (
                refresher.refresh_reply,
                withdrawn.ap_id,
                FediRemoteState.REPLY,
            ),
            "reply of a suspended account": (
                refresher.refresh_reply,
                suspended.ap_id,
                FediRemoteState.REPLY,
            ),
            "actor": (refresher.refresh_actor, EVE, FediRemoteState.ACTOR),
            "list": (
                refresher.refresh_list_note,
                "https://fine.example/notes/list",
                FediRemoteState.NOTE,
            ),
        }

        for name, (refresh, ap_id, kind) in asked.items():
            with self.subTest(name):
                FediRemoteState.objects.create(ap_id=ap_id, kind=kind, host="fine.example")
                with patch(
                    "fedi.services.refresher._http_get_ap", return_value=(503, None, None)
                ) as fetched:
                    result = refresh(ap_id)
                fetched.assert_not_called()
                self.assertTrue(result["ok"])
                self.assertIn(result["reason"], {"not-refetchable", "suspended"})
                self.assertFalse(FediRemoteState.objects.filter(ap_id=ap_id, kind=kind).exists())

    def test_the_answer_under_a_removed_one_does_not_name_its_author(self):
        def answer(name, removed, *children):
            return SimpleNamespace(
                author_display_name=name,
                author_username=name.lower(),
                removed=removed,
                child_nodes=list(children),
            )

        under_a_removed = answer("Hal", False)
        under_a_kept = answer("Ivy", False)
        thread = [
            answer("Eve", False, answer("Grace", True, under_a_removed)),
            answer("Frank", False, answer("Jules", False, under_a_kept)),
        ]

        flatten_thread(thread)

        self.assertEqual(under_a_removed.answers, "")
        self.assertEqual(under_a_kept.answers, "Jules")

    def test_a_removed_entry_about_a_series_is_not_where_a_followed_peer_stands(self):
        show = TvShow.objects.create(tmdb_id=1399, title="Severance")
        season = TvSeason.objects.create(show=show, season_number=1, episode_count=9)
        episode = TvEpisode.objects.create(season=season, episode_number=3)
        for actor_id in (GRACE, HAL):
            FediFollowing.objects.create(
                actor=self.actor, remote_actor_id=actor_id, state=FediFollowing.ACCEPTED
            )
            # Kept as minted: NeoDB's addresses end in a slash.
            FediRemoteTvReview.objects.create(
                ap_id=f"{actor_id}/notes/1/",
                remote_actor_id=actor_id,
                episode=episode,
                watch_state="complete",
                stands="dropped",
                audience="public",
            )
        self.removed(f"{GRACE}/notes/1", GRACE)

        for subject in (show, season):
            with self.subTest(subject=type(subject).__name__):
                rows = {row["actor_id"]: row for row in circle_on(subject, self.alice)}
                self.assertEqual(list(rows), [HAL])
                self.assertEqual((rows[HAL]["state"], rows[HAL]["reached"]), ("dropped", "S01E03"))
