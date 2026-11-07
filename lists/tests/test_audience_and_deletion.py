"""A list whose readers change, or that goes, takes its post down at once.

A post keeps its addressing for life, so a change of audience withdraws it from
the old one in the request and leaves the new post to the next sweep, at a new
address. Deleting a list withdraws its post the same way.
"""

from datetime import timedelta
from unittest.mock import patch

from django.urls import reverse

from fedi import tasks as fedi_tasks
from fedi.audience import AS_PUBLIC
from fedi.models import FediActivity, FediFarewell
from fedi.services import list_notes
from lists.models import List, ListMember, Role
from lists.services import (
    CHANGING,
    PUBLISHED,
    QUIET,
    list_delete,
    list_publish,
    list_update,
)
from lists.tasks import publish_quiet_lists
from notifications.tests.harness import a_member

from .test_publishing import ListsOnTheWire


class AudienceAndDeletionTests(ListsOnTheWire):
    def setUp(self):
        super().setUp()
        self.carol = self.follower()

    def published(self, lst=None):
        lst = lst or self.lst
        self.assertEqual(self.publish(lst), PUBLISHED)
        return self.row(lst).activity

    def moved(self, visibility, lst=None):
        lst = lst or self.lst
        row = self.row(lst)
        return list_update(
            lst=row, title=row.title, description=row.description, visibility=visibility
        )

    @staticmethod
    def again(act):
        return FediActivity.objects.get(pk=act.pk)

    def test_narrowing_a_list_withdraws_its_post_at_once(self):
        act = self.published()

        sent = self.sent(lambda: self.moved("followers"))

        withdrawn = self.again(act)
        self.assertEqual(withdrawn.type, "Delete")
        self.assertIsNotNone(withdrawn.deleted_at)
        self.assertEqual(sent, [self.carol.pk])
        row = self.row(self.lst)
        self.assertEqual((row.activity_id, row.fedi_note_uuid), (None, None))

    def test_the_withdrawal_is_addressed_as_the_post_it_withdraws(self):
        act = self.published()
        note_id = act.payload["object"]["id"]

        self.moved("followers")

        withdrawal = self.again(act).payload
        self.assertEqual(withdrawal["object"], note_id)
        self.assertEqual(withdrawal["to"], [AS_PUBLIC])
        self.assertEqual(withdrawal["cc"], [self.alice.fediactor.followers_url])

    def test_the_new_post_is_written_after_the_quiet_at_a_new_address(self):
        act = self.published()
        self.moved("followers")

        self.assertEqual(self.publish(now=self.quiet() - timedelta(seconds=1)), CHANGING)
        sent = self.sent(self.publish)

        new = self.row(self.lst).activity
        self.assertNotEqual(new.pk, act.pk)
        self.assertEqual((new.type, new.visibility), ("Create", "followers"))
        self.assertNotEqual(new.payload["object"]["id"], act.payload["object"]["id"])
        self.assertEqual(
            new.payload["object"]["relatedWith"][0]["id"],
            act.payload["object"]["relatedWith"][0]["id"],
        )
        self.assertEqual(sent, [self.carol.pk])

    def test_an_old_note_address_is_never_reused(self):
        addresses = [self.published().payload["object"]["id"]]
        for visibility in ("followers", "public", "unlisted"):
            self.moved(visibility)
            addresses.append(self.published().payload["object"]["id"])

        self.assertEqual(len(set(addresses)), 4)

    def test_making_a_list_private_sends_a_delete_and_announces_nothing(self):
        act = self.published()

        withdrawn = self.sent(lambda: self.moved("direct"))
        announced = self.sent(self.publish)

        self.assertEqual(withdrawn, [self.carol.pk])
        self.assertEqual(self.again(act).type, "Delete")
        self.assertEqual(announced, [])
        self.assertEqual(self.row(self.lst).activity.visibility, "direct")

    def test_making_a_private_list_public_sends_nothing_back_and_announces_it(self):
        lst = self.made(title="Mine", visibility="direct")
        act = self.published(lst)

        withdrawn = self.sent(lambda: self.moved("public", lst))
        announced = self.sent(lambda: self.publish(lst))

        self.assertEqual(withdrawn, [])
        self.assertEqual(self.again(act).type, "Delete")
        self.assertEqual(announced, [self.carol.pk])
        new = self.row(lst).activity
        self.assertEqual((new.type, new.visibility), ("Create", "public"))

    def test_a_record_list_moved_to_another_audience_is_announced(self):
        List.objects.filter(pk=self.lst.pk).update(news=False)
        self.assertTrue(self.published().backfilled)
        self.moved("unlisted")

        announced = self.sent(self.publish)

        new = self.row(self.lst).activity
        self.assertFalse(new.backfilled)
        self.assertEqual(announced, [self.carol.pk])

    def test_an_editor_never_moves_the_audience(self):
        act = self.published()
        bob = a_member("bob")
        ListMember.objects.create(list=self.lst, user=bob, role=Role.EDITOR)
        self.client.force_login(bob)

        self.client.post(
            reverse("list_edit", args=[self.lst.pk]),
            {"title": "Ghibli", "description": "", "visibility": "direct"},
        )

        row = self.row(self.lst)
        self.assertEqual(row.visibility, "public")
        self.assertEqual(row.activity_id, act.pk)
        self.assertEqual(self.again(act).type, "Create")

    def test_deleting_a_list_withdraws_its_post(self):
        act = self.published()

        sent = self.sent(lambda: list_delete(lst=self.lst))

        self.assertFalse(List.objects.filter(pk=self.lst.pk).exists())
        withdrawn = self.again(act)
        self.assertEqual(withdrawn.type, "Delete")
        self.assertEqual(withdrawn.payload["object"], act.payload["object"]["id"])
        self.assertEqual(sent, [self.carol.pk])

    def test_deleting_a_list_never_published_sends_nothing(self):
        sent = self.sent(lambda: list_delete(lst=self.lst))

        self.assertEqual(sent, [])
        self.assertFalse(FediActivity.objects.exists())

    def test_deleting_a_list_withdraws_the_post_its_latest_publication_wrote(self):
        first = self.published()
        stale = self.row(self.lst)
        self.assertEqual(stale.activity.pk, first.pk)
        self.moved("followers")
        latest = self.published()

        list_delete(lst=stale)

        self.assertEqual(self.again(latest).type, "Delete")
        self.assertEqual(self.again(latest).payload["object"], latest.payload["object"]["id"])

    def test_narrowing_withdraws_the_post_a_publication_wrote_after_the_page_was_read(self):
        stale = self.row(self.lst)
        latest = self.published()

        sent = self.sent(
            lambda: list_update(
                lst=stale, title=stale.title, description="", visibility="followers"
            )
        )

        self.assertEqual(self.again(latest).type, "Delete")
        self.assertEqual(sent, [self.carol.pk])

    def test_a_sweep_after_a_deletion_writes_nothing(self):
        self.stilled(self.lst)
        list_delete(lst=self.lst)

        self.assertEqual(publish_quiet_lists(), 0)
        self.assertEqual(list_publish(list_id=self.lst.pk, now=self.lst.updated_at + QUIET), "gone")
        self.assertFalse(FediActivity.objects.exists())

    def test_erasing_an_owner_with_lists_succeeds_and_withdraws_nothing_per_list(self):
        self.published()
        self.published(self.made(title="Second"))

        with (
            patch.object(fedi_tasks.deliver_activity, "delay") as delivered,
            patch.object(fedi_tasks.deliver_farewell, "delay") as farewell,
            patch.object(list_notes, "withdraw_note", wraps=list_notes.withdraw_note) as withdrawn,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.alice.delete()

        self.assertFalse(List.objects.exists())
        self.assertFalse(FediActivity.objects.exists())
        withdrawn.assert_not_called()
        delivered.assert_not_called()
        self.assertEqual(FediFarewell.objects.count(), 1)
        farewell.assert_called_once()
