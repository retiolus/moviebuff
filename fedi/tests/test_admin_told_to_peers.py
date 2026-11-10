"""The admin panels whose rows other servers hold a copy of, and why they only show.

An edit made here tells no peer anything. A follow deleted here would still stand
on the other server; a post deleted here would take its answers with it while the
peer went on serving it; an actor deleted here would leave its account behind, to
be given a new key on the next save of its profile. Deleting the member is the
way an account goes, and it has to keep working through these panels' refusals.
The actor panel never shows the private key.
"""

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from fedi.models import FediActivity, FediActor, FediFollower, FediFollowing, FediReply


class ToldToPeersAdminTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.staff = User.objects.create_superuser("root", password="pwd")
        cls.member = User.objects.create_user("dave", password="pwd")
        cls.actor = cls.member.fediactor
        peer = "https://peer.example/users/bob"
        cls.follower = FediFollower.objects.create(
            actor=cls.actor,
            remote_actor_id=peer,
            inbox=f"{peer}/inbox",
            state=FediFollower.ACCEPTED,
        )
        cls.following = FediFollowing.objects.create(
            actor=cls.actor, remote_actor_id=peer, state=FediFollowing.ACCEPTED
        )
        cls.activity = FediActivity.objects.create(
            actor=cls.actor,
            ap_id=f"{cls.actor.actor_id}/activities/1",
            type="Create",
            payload={"type": "Create"},
        )
        cls.reply = FediReply.objects.create(
            parent=cls.activity,
            parent_note_id=f"{cls.actor.actor_id}/notes/1",
            ap_id="https://peer.example/notes/9",
            author_actor_id=peer,
            content_html="<p>Same</p>",
            published=timezone.now(),
        )
        cls.rows = [cls.actor, cls.follower, cls.following, cls.activity, cls.reply]

    def setUp(self):
        self.client.force_login(self.staff)

    def _url(self, row, view, *args):
        meta = row._meta
        return reverse(f"admin:{meta.app_label}_{meta.model_name}_{view}", args=args)

    def test_each_row_can_still_be_read(self):
        for row in self.rows:
            with self.subTest(model=type(row).__name__):
                listed = self.client.get(self._url(row, "changelist"))
                shown = self.client.get(self._url(row, "change", row.pk))

                self.assertEqual(listed.status_code, 200)
                self.assertEqual(shown.status_code, 200)

    def test_no_row_can_be_deleted_by_hand(self):
        for row in self.rows:
            with self.subTest(model=type(row).__name__):
                asked = self.client.post(self._url(row, "delete", row.pk), {"post": "yes"})
                in_bulk = self.client.post(
                    self._url(row, "changelist"),
                    {"action": "delete_selected", "_selected_action": [row.pk], "post": "yes"},
                )

                self.assertEqual(asked.status_code, 403)
                self.assertNotEqual(in_bulk.status_code, 500)
                self.assertTrue(type(row).objects.filter(pk=row.pk).exists())

    def test_no_row_can_be_changed_by_hand(self):
        answer = self.client.post(
            self._url(self.follower, "change", self.follower.pk),
            {
                "actor": self.actor.pk,
                "remote_actor_id": "https://elsewhere.example/x",
                "inbox": "https://elsewhere.example/x/inbox",
                "state": FediFollower.PENDING,
            },
        )

        self.assertEqual(answer.status_code, 403)
        self.follower.refresh_from_db()
        self.assertEqual(self.follower.state, FediFollower.ACCEPTED)

    def test_no_row_can_be_written_by_hand(self):
        for row in self.rows:
            with self.subTest(model=type(row).__name__):
                answer = self.client.get(self._url(row, "add"))

                self.assertEqual(answer.status_code, 403)

    def test_the_actor_panel_never_prints_the_private_key(self):
        key = FediActor.objects.get(pk=self.actor.pk).private_key_pem
        body = key.splitlines()[1]

        page = self.client.get(self._url(self.actor, "change", self.actor.pk))

        self.assertNotIn(body, page.content.decode())
        self.assertIn(self.actor.public_key_pem.splitlines()[1], page.content.decode())

    def test_a_member_can_still_be_erased_from_the_users_panel(self):
        """The cascade reaches every panel above, and none of them may stop it."""
        User = get_user_model()
        url = reverse(
            f"admin:{User._meta.app_label}_{User._meta.model_name}_delete", args=[self.member.pk]
        )

        with self.captureOnCommitCallbacks(execute=False):
            answer = self.client.post(url, {"post": "yes"})

        self.assertEqual(answer.status_code, 302)
        self.assertFalse(User.objects.filter(pk=self.member.pk).exists())
        self.assertFalse(FediActor.objects.filter(pk=self.actor.pk).exists())

    def test_members_can_still_be_erased_in_bulk(self):
        User = get_user_model()

        with self.captureOnCommitCallbacks(execute=False):
            answer = self.client.post(
                reverse(f"admin:{User._meta.app_label}_{User._meta.model_name}_changelist"),
                {"action": "delete_selected", "_selected_action": [self.member.pk], "post": "yes"},
            )

        self.assertEqual(answer.status_code, 302)
        self.assertFalse(User.objects.filter(pk=self.member.pk).exists())
