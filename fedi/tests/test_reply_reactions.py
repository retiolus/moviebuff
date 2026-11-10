"""An answer is a post, and can be liked and boosted as one."""

import uuid
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from fedi.models import FediActor, FediReaction, FediRemoteActor, FediReply
from fedi.selectors import strip_replies
from fedi.services.reactions import known_post, put_reaction

REMOTE_HOST = "peer.example"
REMOTE_ACTOR_ID = f"https://{REMOTE_HOST}/users/bob"


def peer_answer(note_id, said="Loved it too"):
    """Store one answer a peer sent us, as the inbox would have stored it."""
    ap_id = f"https://{REMOTE_HOST}/replies/{uuid.uuid4()}"
    return FediReply.objects.create(
        parent_note_id=note_id,
        ap_id=ap_id,
        author_actor_id=REMOTE_ACTOR_ID,
        author_display_name="bob",
        author_username="bob",
        content_html=f"<p>{said}</p>",
        published=timezone.now(),
        raw={
            "id": ap_id,
            "type": "Note",
            "attributedTo": REMOTE_ACTOR_ID,
            "content": f"<p>{said}</p>",
        },
    )


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
    CELERY_TASK_ALWAYS_EAGER=False,
)
class ReplyReactionTests(TestCase):
    NOTE = "https://example.com/notes/1"

    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.user = User.objects.create_user(username="alice", password="pwd")
        cls.actor = FediActor.objects.get(user=cls.user)
        FediRemoteActor.objects.create(
            id=REMOTE_ACTOR_ID, username="bob", host=REMOTE_HOST, is_moviebuff=True
        )

    def test_a_peer_s_answer_is_a_post_this_server_holds(self):
        # It is held as a reply and nowhere else, which is exactly why the one
        # kind of post that could not be liked or boosted was the answer.
        answer = peer_answer(self.NOTE)
        self.assertEqual(known_post(answer.ap_id, reader=None)["id"], answer.ap_id)

    def test_an_answer_taken_down_is_no_longer_a_post_to_react_to(self):
        answer = peer_answer(self.NOTE)
        answer.deleted_at = timezone.now()
        answer.save()
        self.assertIsNone(known_post(answer.ap_id, reader=None))

    def test_liking_an_answer_tells_whoever_wrote_it(self):
        answer = peer_answer(self.NOTE)
        with patch("fedi.tasks.send_to_actor.delay") as sent:
            reaction = put_reaction(self.actor, FediReaction.LIKE, answer.ap_id)
        self.assertIsNotNone(reaction)
        _actor_id, target, payload = sent.call_args.args
        self.assertEqual(target, REMOTE_ACTOR_ID)
        self.assertEqual(payload["type"], "Like")
        self.assertEqual(payload["object"], answer.ap_id)

    def test_an_answer_carries_what_has_been_put_on_it(self):
        answer = peer_answer(self.NOTE)
        with patch("fedi.tasks.send_to_actor.delay"):
            put_reaction(self.actor, FediReaction.LIKE, answer.ap_id)
        strip_replies([answer], self.actor)
        self.assertEqual(answer.reactions["likes"], 1)
        self.assertTrue(answer.reactions["liked"])
        self.assertTrue(answer.reactions["can_act"])

    def test_a_reader_who_cannot_act_is_shown_the_count_and_no_control(self):
        answer = peer_answer(self.NOTE)
        strip_replies([answer], None)
        self.assertFalse(answer.reactions["can_act"])
        self.assertEqual(answer.reactions["likes"], 0)

    def test_the_thread_under_a_card_offers_the_heart(self):
        answer = peer_answer(self.NOTE)
        strip_replies([answer], self.actor)
        self.client.force_login(self.user)
        # Straight at the endpoint the control posts to, which is the same one
        # a post's own heart uses.
        response = self.client.post("/posts/like", {"note_id": answer.ap_id, "next": "/local"})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(
            FediReaction.objects.filter(
                actor=self.actor, kind=FediReaction.LIKE, object_id=answer.ap_id
            ).exists()
        )
