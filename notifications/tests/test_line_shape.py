"""What a notification line shows, and where each part of it leads.

A line used to be a sentence and a scrap of grey text: it said that somebody
liked your post without saying which post, and the only way to a profile was to
hit a thirty-two pixel disc that for an account with no picture is a grey
circle. This is what the line says now — the poster and the title of what was
liked, the words of an answer, names that are links, and the one action worth
offering from a line about somebody following.
"""

from datetime import timedelta

from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from fedi.models import FediReply
from fedi.services.replies import post_reply
from movies.models import Movie
from notifications import services as notify
from notifications.models import Notification
from notifications.selectors import group_stream, lines_for, previews_for
from users.models import UserProfile

from .harness import a_member, a_post, note_iri

PEER = "https://peer.example/users/bob"


def a_peer_actor(actor_id=PEER, username="bob", name="Bob"):
    """How ``services.notify`` is handed whoever acted."""
    return {
        "actor_id": actor_id,
        "name": name,
        "handle": f"@{username}@peer.example",
        "avatar": "",
        "url": f"/remote/peer.example/{username}",
    }


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class NotificationLineTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = a_member("alice")
        cls.movie = Movie.objects.create(
            tmdb_id=438631,
            title="Dune",
            overview="",
            release_date="2021-09-15",
            tmdb_poster_path="/poster.jpg",
        )
        cls.note_id = a_post(
            cls.user,
            title="Dune (2021)",
            content=(
                f'Watched <a href="https://example.com/movies/details/{cls.movie.id}/">'
                "Dune (2021)</a>."
            ),
        )

    def setUp(self):
        self.client.force_login(self.user)

    def raise_like(self):
        return notify.reacted("Like", self.note_id, a_peer_actor(), f"{PEER}#likes/1")

    def page(self):
        return self.client.get(reverse("notifications"))

    def lines(self):
        return lines_for(list(group_stream(self.user)), self.user)

    # --- which post it was about ---------------------------------------------

    def test_a_like_says_which_post_it_was_about(self):
        self.raise_like()
        preview = self.lines()[0]["preview"]
        self.assertEqual(preview["title"], "Dune")
        self.assertEqual(preview["year"], 2021)
        self.assertTrue(preview["poster"])

    def test_it_leads_to_the_post_and_not_to_the_film(self):
        # What happened, happened to something they wrote.
        self.raise_like()
        self.assertEqual(self.lines()[0]["preview"]["href"], self.note_id)

    def test_the_page_draws_it(self):
        self.raise_like()
        response = self.page()
        self.assertContains(response, "notif-about")
        self.assertContains(response, "Dune")
        self.assertContains(response, "liked your post.")

    def test_an_answer_shows_its_words_under_the_post_it_answers(self):
        reply = FediReply.objects.create(
            parent_note_id=self.note_id,
            ap_id=f"{PEER}/replies/1",
            author_actor_id=PEER,
            author_username="bob",
            content_html="<p>Loved it too</p>",
            published=timezone.now(),
        )
        notify.replied(reply, a_peer_actor())
        preview = self.lines()[0]["preview"]
        self.assertEqual(preview["words"], "Loved it too")
        self.assertFalse(preview["on_answer"])
        self.assertEqual(preview["title"], "Dune")
        # Straight to the words, not to the top of the thread.
        self.assertEqual(preview["href"], f"{self.note_id}#reply-{reply.id}")

    def test_what_is_done_to_an_answer_says_it_was_the_answer(self):
        # The film card alone read as the entry, which they may never have written.
        mine = post_reply(self.user.fediactor, self.note_id, "Loved the sand")
        for n, (verb, said) in enumerate((("Like", "liked"), ("Announce", "shared"))):
            with self.subTest(verb=verb):
                Notification.objects.all().delete()
                notify.reacted(verb, mine.ap_id, a_peer_actor(), f"{PEER}#{verb}/{n}")
                preview = self.lines()[0]["preview"]
                self.assertTrue(preview["on_answer"])
                self.assertEqual(preview["words"], "Loved the sand")
                self.assertEqual(preview["title"], "Dune")
                self.assertEqual(preview["href"], f"{self.note_id}#reply-{mine.id}")
                self.assertContains(self.page(), f"{said} your reply.")

    def test_an_answer_to_an_answer_says_it_answered_the_reply(self):
        mine = post_reply(self.user.fediactor, self.note_id, "Loved the sand")
        theirs = FediReply.objects.create(
            parent_note_id=self.note_id,
            parent_reply=mine,
            in_reply_to=mine.ap_id,
            depth=2,
            ap_id=f"{PEER}/replies/2",
            author_actor_id=PEER,
            author_username="bob",
            content_html="<p>So did I</p>",
            published=timezone.now(),
        )
        notify.replied(theirs, a_peer_actor())
        preview = self.lines()[0]["preview"]
        self.assertTrue(preview["on_answer"])
        self.assertEqual(preview["words"], "So did I")
        self.assertEqual(preview["href"], f"{self.note_id}#reply-{theirs.id}")
        self.assertContains(self.page(), "answered your reply.")

    def test_a_mention_shows_the_words_and_no_post(self):
        # The post is on somebody else's server and this one keeps no copy.
        elsewhere = "https://peer.example/notes/9"
        notify.mentioned(
            self.user,
            a_peer_actor(),
            {"id": elsewhere, "content": "<p>@alice have you seen this</p>"},
        )
        preview = self.lines()[0]["preview"]
        self.assertEqual(preview["title"], "")
        self.assertIn("have you seen this", preview["words"])
        self.assertEqual(preview["href"], elsewhere)

    def test_a_follow_is_about_nobody_s_post(self):
        notify.followed(self.user, a_peer_actor())
        self.assertEqual(self.lines()[0]["preview"]["title"], "")
        self.assertEqual(self.lines()[0]["preview"]["words"], "")

    def test_a_post_that_has_been_taken_down_leaves_the_line_standing(self):
        from fedi.models import FediActivity

        self.raise_like()
        FediActivity.objects.update(deleted_at=timezone.now())
        self.assertEqual(self.lines()[0]["preview"]["title"], "")
        self.assertEqual(self.page().status_code, 200)

    # --- reaching the person --------------------------------------------------

    def test_the_name_in_the_sentence_is_a_link(self):
        self.raise_like()
        self.assertIn('href="/remote/peer.example/bob"', self.lines()[0]["who"])
        self.assertContains(self.page(), "notif-who")

    def test_a_name_a_peer_wrote_is_escaped(self):
        notify.reacted(
            "Like",
            self.note_id,
            a_peer_actor(name="<script>alert(1)</script>"),
            f"{PEER}#likes/2",
        )
        said = self.lines()[0]["who"]
        self.assertNotIn("<script>", said)
        self.assertIn("&lt;script&gt;", said)

    def test_a_pile_names_two_and_counts_the_rest(self):
        for n in range(4):
            notify.reacted(
                "Like",
                self.note_id,
                a_peer_actor(actor_id=f"{PEER}{n}", username=f"bob{n}", name=f"Bob {n}"),
                f"{PEER}#likes/{n}",
            )
        said = self.lines()[0]["who"]
        self.assertEqual(said.count("<a "), 2)
        self.assertIn("2 others", said)

    # --- following back -------------------------------------------------------

    def test_one_follower_is_offered_a_button(self):
        notify.followed(self.user, a_peer_actor())
        response = self.page()
        self.assertContains(response, "follow-panel")
        self.assertContains(response, "@bob@peer.example")

    def test_a_pile_of_followers_is_offered_none(self):
        # It would be a button for whichever of them arrived last.
        for n in range(3):
            notify.followed(self.user, a_peer_actor(actor_id=f"{PEER}{n}", username=f"bob{n}"))
        self.assertNotContains(self.page(), "follow-panel")

    def test_nothing_is_offered_on_a_line_about_a_post(self):
        self.raise_like()
        self.assertNotContains(self.page(), "follow-panel")

    def test_a_row_stored_with_a_name_no_address_can_hold_leaves_the_page_up(self):
        for kind, raise_it in (("follow", notify.followed), ("accept", notify.follow_accepted)):
            for handle_name in ("a/b", "../.."):
                with self.subTest(kind=kind, name=handle_name):
                    Notification.objects.all().delete()
                    raise_it(
                        self.user,
                        {**a_peer_actor(username=handle_name), "url": ""},
                    )
                    self.client.force_login(self.user)
                    response = self.page()
                    self.assertEqual(response.status_code, 200)
                    self.assertNotContains(response, "follow-panel")
                    for narrowed in ("follows", "mentions"):
                        response = self.client.get(reverse("notifications"), {"kind": narrowed})
                        self.assertEqual(response.status_code, 200)
                    self.user.userprofile.refresh_from_db()
                    self.assertIsNotNone(self.user.userprofile.notifications_seen_at)

    # --- where the reading stopped --------------------------------------------

    def test_the_rule_falls_between_what_is_new_and_what_is_not(self):
        old = self.raise_like()
        Notification.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(days=2))
        UserProfile.objects.filter(user=self.user).update(
            notifications_seen_at=timezone.now() - timedelta(days=1)
        )
        notify.followed(self.user, a_peer_actor())

        marker = UserProfile.objects.get(user=self.user).notifications_seen_at
        lines = lines_for(list(group_stream(self.user)), self.user, marker=marker)
        self.assertTrue(lines[0]["unread"])
        self.assertTrue(lines[1].get("first_seen"))

    def test_no_rule_when_everything_is_already_read(self):
        self.raise_like()
        UserProfile.objects.filter(user=self.user).update(notifications_seen_at=timezone.now())
        marker = UserProfile.objects.get(user=self.user).notifications_seen_at
        lines = lines_for(list(group_stream(self.user)), self.user, marker=marker)
        self.assertFalse(any(line.get("first_seen") for line in lines))

    # --- cost -----------------------------------------------------------------

    def cost_of(self, many: int) -> int:
        """How many queries it takes to say what ``many`` lines are about."""
        Notification.objects.all().delete()
        for n in range(many):
            notify.reacted(
                "Like",
                a_post(self.user, note_id=note_iri()),
                a_peer_actor(actor_id=f"{PEER}{n}", username=f"bob{n}"),
                f"{PEER}#likes/{n}",
            )
        rows = list(Notification.objects.all())
        with CaptureQueriesContext(connection) as caught:
            previews_for(rows, self.user)
        return len(caught)

    def test_the_cost_does_not_grow_with_the_screenful(self):
        # Everything is read for the whole page at once — the posts, the movies
        # under them and the pages they open on — so twelve lines cost what
        # three do. A query apiece is what this replaced.
        self.assertEqual(self.cost_of(3), self.cost_of(12))
