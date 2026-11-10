"""What an erased account leaves in rows that name it by address.

A cascade reaches what is held by relation. It does not reach a row that wrote
the person down: a reply carrying their name, their handle, their picture and
their words under somebody else's post; a follow line on another member's
account; a like or a boost a peer left on a post that no longer exists. All of it
survives the account it is about, and all of it is the account it is about.

The peer path has swept this since the day it was written. The local one —
a member erased from the admin or a shell — swept only their notifications.
"""

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from fedi.models import (
    FediActivity,
    FediFollower,
    FediFollowing,
    FediLike,
    FediReply,
    FediShare,
)
from movies.models import Movie, Watched


class ErasingAMemberTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.leaving = User.objects.create_user("dave", password="pwd")
        cls.staying = User.objects.create_user("erin", password="pwd")
        cls.actor_id = cls.leaving.fediactor.actor_id
        movie = Movie.objects.create(tmdb_id=9, title="Stalker", overview="", tmdb_poster_path="")
        cls.watched = Watched.objects.create(
            user=cls.leaving, movie=movie, watched_date=timezone.now()
        )
        cls.note_id = cls.watched.ap_object_id

        # What the member left under somebody else's post.
        cls.reply = FediReply.objects.create(
            parent_note_id="https://peer.example/notes/7",
            ap_id=f"{cls.actor_id}/replies/1",
            author_actor_id=cls.actor_id,
            author_display_name="Dave",
            author_username="dave",
            author_avatar_url="https://example.com/dave.jpg",
            author_profile_url=cls.actor_id,
            content_html="<p>I loved it</p>",
            published=timezone.now(),
        )
        # What somebody else's account holds about them.
        FediFollower.objects.create(
            actor=cls.staying.fediactor,
            remote_actor_id=cls.actor_id,
            inbox=f"{cls.actor_id}/inbox",
            state=FediFollower.ACCEPTED,
        )
        FediFollowing.objects.create(
            actor=cls.staying.fediactor,
            remote_actor_id=cls.actor_id,
            state=FediFollowing.ACCEPTED,
        )
        # What a peer left on their post.
        FediLike.objects.create(
            parent_note_id=cls.note_id,
            ap_id="https://peer.example/likes/1",
            actor_id="https://peer.example/users/bob",
        )
        FediShare.objects.create(
            parent_note_id=cls.note_id,
            ap_id="https://peer.example/announces/1",
            actor_id="https://peer.example/users/bob",
        )

    def erase(self):
        self.leaving.delete()

    def test_their_reply_is_taken_down_and_emptied(self):
        self.erase()

        reply = FediReply.objects.get(pk=self.reply.pk)
        self.assertIsNotNone(reply.deleted_at, "the reply is still shown")
        # Invisible is not erased: the four columns that hold the person, and
        # the words, were copied onto the row when it was written.
        self.assertEqual(reply.author_display_name, "")
        self.assertEqual(reply.author_username, "")
        self.assertEqual(reply.author_avatar_url, "")
        self.assertEqual(reply.content_html, "")
        self.assertEqual(reply.raw, {})

    def test_the_lines_another_account_holds_about_them_go(self):
        self.erase()

        self.assertFalse(FediFollower.objects.filter(remote_actor_id=self.actor_id).exists())
        self.assertFalse(FediFollowing.objects.filter(remote_actor_id=self.actor_id).exists())

    def test_the_reactions_left_on_their_posts_go_with_the_posts(self):
        # Filed under the note they are about, so they outlive it as rows
        # pointing at a post this server no longer serves.
        self.erase()

        self.assertFalse(FediLike.objects.filter(parent_note_id=self.note_id).exists())
        self.assertFalse(FediShare.objects.filter(parent_note_id=self.note_id).exists())

    def test_what_belongs_to_the_member_who_stays_is_untouched(self):
        mine = FediReply.objects.create(
            parent_note_id="https://peer.example/notes/7",
            ap_id=f"{self.staying.fediactor.actor_id}/replies/1",
            author_actor_id=self.staying.fediactor.actor_id,
            author_display_name="Erin",
            content_html="<p>mine</p>",
            published=timezone.now(),
        )

        self.erase()

        mine.refresh_from_db()
        self.assertIsNone(mine.deleted_at)
        self.assertEqual(mine.author_display_name, "Erin")
        self.assertTrue(get_user_model().objects.filter(pk=self.staying.pk).exists())

    def test_the_account_is_gone_with_its_posts(self):
        actor_id = self.actor_id

        self.erase()

        self.assertFalse(FediActivity.objects.filter(actor__actor_id=actor_id).exists())
