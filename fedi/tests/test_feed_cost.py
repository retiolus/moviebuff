"""What a feed reads to draw a screenful, and what it shows once it has."""

from __future__ import annotations

import uuid

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from fedi.models import (
    FediActivity,
    FediBoost,
    FediFollowing,
    FediRemoteActivity,
    FediRemoteActor,
)
from users.models import UserProfile

REMOTE_HOST = "remote.example"
REMOTE_ACTOR_ID = f"https://{REMOTE_HOST}/actors/bob"


def note_payload(
    *, activity_id, note_id, content, kind="Create", actor="", published=None, titled=True
):
    """One activity, shaped the way both sides of the federation send them."""
    obj = {
        "id": note_id,
        "type": "Note",
        "content": content,
        "tag": [{"type": "Movie", "name": "Dune", "href": "https://example.com/movies/1"}]
        if titled
        else [],
    }
    if published is not None:
        obj["published"] = published.isoformat()
    return {
        "@context": ["https://www.w3.org/ns/activitystreams"],
        "id": activity_id,
        "type": kind,
        "actor": actor,
        "object": obj,
    }


def reads_every_payload(queries) -> list[str]:
    """Return the queries that fetch payloads without saying how many."""
    offenders = []
    for sql in queries:
        selected = sql.split(" FROM ")[0]
        if '"payload"' in selected and " LIMIT " not in sql:
            offenders.append(sql)
    return offenders


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class FeedTestCase(TestCase):
    def setUp(self):
        User = get_user_model()
        self.alice = User.objects.create_user(username="alice", password="pwd")
        self.bob = User.objects.create_user(username="bob", password="pwd")
        self.alice_actor = self.alice.fediactor
        self.bob_actor = self.bob.fediactor
        self.remote_actor = FediRemoteActor.objects.create(
            id=REMOTE_ACTOR_ID,
            username="bob",
            host=REMOTE_HOST,
            display_name="Bobby",
            is_moviebuff=True,
            last_synced_at=timezone.now(),
        )

    def follow(self, actor_id):
        FediFollowing.objects.create(
            actor=self.alice_actor,
            remote_actor_id=actor_id,
            state=FediFollowing.ACCEPTED,
        )

    def local_note(self, actor, content, *, note_id=None, kind="Create", when=None, titled=True):
        note_id = note_id or f"https://example.com/notes/{uuid.uuid4()}"
        activity_id = f"https://example.com/activity/{uuid.uuid4()}"
        row = FediActivity.objects.create(
            actor=actor,
            ap_id=activity_id,
            type=kind,
            payload=note_payload(
                activity_id=activity_id,
                note_id=note_id,
                content=content,
                kind=kind,
                actor=actor.actor_id,
                titled=titled,
            ),
            visibility="public",
        )
        if when is not None:
            FediActivity.objects.filter(pk=row.pk).update(created_at=when)
        return note_id

    def remote_note(
        self, content, *, note_id=None, kind="Create", when=None, titled=True, author=None
    ):
        author = author or self.remote_actor
        note_id = note_id or f"https://{author.host}/note/{uuid.uuid4()}"
        activity_id = f"https://{author.host}/act/{uuid.uuid4()}"
        row = FediRemoteActivity.objects.create(
            remote_actor=author,
            ap_id=activity_id,
            type=kind,
            payload=note_payload(
                activity_id=activity_id,
                note_id=note_id,
                content=content,
                kind=kind,
                actor=author.id,
                # A peer's post says when it was written, and a page of them is ordered by that,
                # not by when we stored it.
                published=when,
                titled=titled,
            ),
        )
        if when is not None:
            FediRemoteActivity.objects.filter(pk=row.pk).update(created_at=when)
        return note_id

    def body_of(self, url, **kwargs):
        response = self.client.get(url, **kwargs)
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def queries_for(self, url, **kwargs):
        with CaptureQueriesContext(connection) as captured:
            self.client.get(url, **kwargs)
        return [q["sql"] for q in captured.captured_queries]


class AnEditIsTheSameViewingTests(FeedTestCase):
    """A note that was corrected is one card, showing the correction."""

    def test_a_page_of_somebody_s_movies_shows_the_edit(self):
        note_id = self.local_note(self.alice_actor, "said first")
        self.local_note(self.alice_actor, "said better", note_id=note_id, kind="Update")

        body = self.body_of(reverse("actor", args=["alice"]) + "?tab=activity")

        self.assertIn("said better", body)
        self.assertNotIn("said first", body)
        self.assertEqual(body.count(f'data-item-key="{note_id}"'), 1)

    def test_the_number_beside_the_tab_counts_notes_not_activities(self):
        note_id = self.local_note(self.alice_actor, "said first")
        self.local_note(self.alice_actor, "said better", note_id=note_id, kind="Update")
        self.local_note(self.alice_actor, "something else")

        self.client.force_login(self.alice)
        body = self.body_of(reverse("actor", args=["alice"]) + "?tab=watched")

        self.assertRegex(
            body,
            r'(?s)\?tab=activity".*?Activity\s*<span class="quiet-badge[^>]*>\s*2\s*</span>',
        )

    def test_this_server_s_feed_shows_the_edit(self):
        note_id = self.local_note(self.bob_actor, "said first")
        self.local_note(self.bob_actor, "said better", note_id=note_id, kind="Update")

        body = self.body_of(reverse("local_timeline"))

        self.assertIn("said better", body)
        self.assertNotIn("said first", body)

    def test_a_peer_s_page_shows_the_edit(self):
        note_id = self.remote_note("said first")
        self.remote_note("said better", note_id=note_id, kind="Update")

        body = self.body_of(reverse("remote_profile", args=[REMOTE_HOST, "bob"]))

        self.assertIn("said better", body)
        self.assertNotIn("said first", body)

    def test_the_feed_of_accounts_you_follow_shows_the_edit_from_either_side(self):
        self.follow(self.bob_actor.actor_id)
        self.follow(REMOTE_ACTOR_ID)
        local_note = self.local_note(self.bob_actor, "here first")
        self.local_note(self.bob_actor, "here better", note_id=local_note, kind="Update")
        remote_note = self.remote_note("there first")
        self.remote_note("there better", note_id=remote_note, kind="Update")

        self.client.force_login(self.alice)
        body = self.body_of(reverse("subscribed_timeline"))

        self.assertIn("here better", body)
        self.assertIn("there better", body)
        self.assertNotIn("here first", body)
        self.assertNotIn("there first", body)

    def test_an_edit_that_drops_its_title_takes_the_post_out_of_the_feed(self):
        self.follow(self.bob_actor.actor_id)
        self.follow(REMOTE_ACTOR_ID)
        local_note = self.local_note(self.bob_actor, "here first")
        self.local_note(
            self.bob_actor, "here aside", note_id=local_note, kind="Update", titled=False
        )
        remote_note = self.remote_note("there first")
        self.remote_note("there aside", note_id=remote_note, kind="Update", titled=False)

        self.client.force_login(self.alice)
        body = self.body_of(reverse("subscribed_timeline"))

        for said in ("here first", "here aside", "there first", "there aside"):
            with self.subTest(said):
                self.assertNotIn(said, body)


class AFeedReadsThePageNotTheAccountTests(FeedTestCase):
    """Nothing on a feed reads a payload it is not going to draw."""

    HOW_MANY = 40

    def fill(self):
        self.follow(self.bob_actor.actor_id)
        self.follow(REMOTE_ACTOR_ID)
        for index in range(self.HOW_MANY):
            self.local_note(self.alice_actor, f"alice {index}")
            self.local_note(self.bob_actor, f"bob {index}")
            self.remote_note(f"remote {index}")

    def assert_bounded(self, url, **kwargs):
        offenders = reads_every_payload(self.queries_for(url, **kwargs))
        self.assertEqual(offenders, [], f"{url} reads every payload it could show")

    def test_a_page_of_somebody_s_movies(self):
        self.fill()
        self.assert_bounded(reverse("actor", args=["alice"]) + "?tab=activity")

    def test_this_server_s_feed(self):
        self.fill()
        self.assert_bounded(reverse("local_timeline"))

    def test_the_feed_of_accounts_you_follow(self):
        self.fill()
        self.client.force_login(self.alice)
        self.assert_bounded(reverse("subscribed_timeline"))

    def test_the_feed_of_accounts_you_follow_costs_the_same_with_other_topics(self):
        self.fill()
        self.client.force_login(self.alice)
        # Once read first, for what a first read keeps in the cache.
        self.client.get(reverse("subscribed_timeline"))
        kept_to_titles = self.queries_for(reverse("subscribed_timeline"))
        UserProfile.objects.filter(user=self.alice).update(feed_shows_other_topics=True)

        with self.assertNumQueries(len(kept_to_titles)):
            self.client.get(reverse("subscribed_timeline"))

    def test_a_peer_s_page_including_its_counts(self):
        self.fill()
        self.assert_bounded(reverse("remote_profile", args=[REMOTE_HOST, "bob"]))
        self.assert_bounded(reverse("remote_profile", args=[REMOTE_HOST, "bob"]) + "?tab=watched")


class TwoTablesReadAsOneListTests(FeedTestCase):
    """The feed that merges this server with the rest still reads as one list."""

    def setUp(self):
        super().setUp()
        self.follow(self.bob_actor.actor_id)
        self.follow(REMOTE_ACTOR_ID)
        # Interleaved on purpose: a page boundary that fell between the two
        # tables would show the wrong thing if either side were read alone.
        now = timezone.now()
        self.expected = []
        for index in range(30):
            when = now - timezone.timedelta(minutes=index)
            # Padded, so that looking for one name in the page cannot find it
            # inside another: "note-1" would be part of "note-10".
            name = f"note-{index:02d}"
            if index % 2:
                self.local_note(self.bob_actor, name, when=when)
            else:
                self.remote_note(name, when=when)
            self.expected.append(name)

    def read_page(self, number):
        body = self.body_of(
            reverse("subscribed_timeline") + f"?page={number}",
            headers={"hx-request": "true"},
        )
        return [name for name in self.expected if name in body]

    def test_the_pages_together_are_the_whole_list_in_order(self):
        self.client.force_login(self.alice)

        first = self.read_page(1)
        second = self.read_page(2)

        self.assertEqual(len(first), 20)
        self.assertEqual(len(second), 10)
        self.assertEqual(first + second, self.expected)
        self.assertEqual(len(set(first + second)), 30)

    def test_passed_on_posts_about_no_title_leave_no_page_short(self):
        stranger = FediRemoteActor.objects.create(
            id="https://third.example/users/carol", username="carol", host="third.example"
        )
        for index in range(25):
            self.remote_note(f"chatter-{index:02d}", author=stranger, titled=False)
            FediBoost.objects.create(
                ap_id=f"https://{REMOTE_HOST}/boosts/{index}",
                booster=self.remote_actor,
                activity=FediRemoteActivity.objects.latest("pk"),
            )
        self.client.force_login(self.alice)

        first = self.read_page(1)
        second = self.read_page(2)

        self.assertEqual(first + second, self.expected)
        self.assertNotIn("chatter-", self.body_of(reverse("subscribed_timeline")))

    def test_the_last_page_says_it_is_the_last(self):
        self.client.force_login(self.alice)

        second = self.body_of(
            reverse("subscribed_timeline") + "?page=2",
            headers={"hx-request": "true"},
        )

        self.assertNotIn("page=3", second)
