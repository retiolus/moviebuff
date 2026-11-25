"""A list is published by the sweep once it has been still for a minute, and only then.

``list_publish`` takes ``now``: a list is made quiet by moving its clock back.
"""

from datetime import timedelta
from unittest.mock import Mock, patch
from urllib.parse import urlparse

from celery.app.task import Task
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection
from django.db.models import F
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from fedi import tasks as fedi_tasks
from fedi.models import FediActivity, FediDelivery, FediFollower, FediFollowing
from fedi.services import list_notes
from fedi.utils import ap_time, note_address
from lists.models import List, ListMember, Role
from lists.selectors import lists_due
from lists.services import (
    CHANGING,
    DOWN,
    GONE,
    NO_IDENTITY,
    OFF,
    PUBLISHED,
    QUIET,
    UNCHANGED,
    entry_add,
    entry_move,
    entry_remove,
    entry_set_note,
    list_create,
    list_delete,
    list_publish,
    list_update,
    member_remove,
    member_share,
)
from lists.tasks import publish_quiet_lists
from movies.models import Movie
from notifications.tests.harness import a_member

AS2 = "application/activity+json"
CAROL = "https://peer.example/users/carol"
DAVE = "https://peer.example/users/dave"


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class ListsOnTheWire(TestCase):
    """What both classes below start from: Alice, two films, and a list holding the first."""

    def setUp(self):
        cache.clear()
        self.alice = a_member("alice")
        self.film = Movie.objects.create(tmdb_id=129, title="Spirited Away", overview="")
        self.other = Movie.objects.create(tmdb_id=128, title="Princess Mononoke", overview="")
        self.lst = self.made()

    def made(self, *, title="Ghibli", visibility="public", owner=None):
        owner = owner or self.alice
        return list_create(
            owner=owner, title=title, visibility=visibility, first_work=self.film, by=owner
        )

    @staticmethod
    def row(lst):
        return List.objects.get(pk=lst.pk)

    def quiet(self, lst=None):
        return self.row(lst or self.lst).updated_at + QUIET

    def publish(self, lst=None, *, now=None):
        lst = lst or self.lst
        return list_publish(list_id=lst.pk, now=now or self.quiet(lst))

    def follower(self, actor_id=CAROL, *, state=FediFollower.ACCEPTED):
        return FediFollower.objects.create(
            actor=self.alice.fediactor,
            remote_actor_id=actor_id,
            inbox=f"{actor_id}/inbox",
            state=state,
        )

    def sent(self, write):
        """Run ``write`` and its on-commit work, and return the follower ids it was sent to."""
        with (
            patch.object(fedi_tasks.deliver_activity, "delay") as delay,
            self.captureOnCommitCallbacks(execute=True),
        ):
            write()
        return [call.args[1] for call in delay.call_args_list]

    @staticmethod
    def posts():
        return FediActivity.objects.filter(type__in=["Create", "Update"], deleted_at__isnull=True)

    @staticmethod
    def stilled(lst, by=timedelta(minutes=2)):
        """Move a list's clock back, as if its last change were ``by`` ago."""
        List.objects.filter(pk=lst.pk).update(updated_at=F("updated_at") - by)


class PublishingTests(ListsOnTheWire):
    def test_a_change_is_published_by_the_first_sweep_after_the_quiet(self):
        status = self.publish()

        self.assertEqual(status, PUBLISHED)
        row = self.row(self.lst)
        act = self.posts().get()
        self.assertEqual(row.activity_id, act.pk)
        self.assertEqual(act.payload["object"]["id"], note_address(row.fedi_note_uuid))
        self.assertEqual(row.note_updated_at, row.updated_at)

    def test_nothing_is_published_while_the_list_is_still_changing(self):
        status = self.publish(now=self.quiet() - timedelta(microseconds=1))

        self.assertEqual(status, CHANGING)
        self.assertFalse(FediActivity.objects.exists())
        row = self.row(self.lst)
        self.assertIsNone(row.activity_id)
        self.assertIsNone(row.note_updated_at)

    def test_a_burst_of_changes_is_published_once(self):
        [entry] = self.lst.entries.all()
        entry_add(lst=self.lst, work=self.other, by=self.alice)
        entry_set_note(entry=entry, note="The bathhouse.")
        entry_move(entry=entry, direction=DOWN)
        list_update(lst=self.row(self.lst), title="Ghibli, slowly", description="")

        self.assertEqual(self.publish(), PUBLISHED)
        self.assertEqual(self.publish(), UNCHANGED)

        act = self.posts().get()
        self.assertEqual(act.type, "Create")
        shelf = act.payload["object"]["relatedWith"][0]
        self.assertEqual((shelf["name"], shelf["totalItems"]), ("Ghibli, slowly", 2))
        first = urlparse(shelf["first"])
        page = self.client.get(f"{first.path}?{first.query}", HTTP_ACCEPT=AS2).json()
        self.assertEqual(
            [item.get("commentText") for item in page["orderedItems"]],
            [None, "The bathhouse."],
        )

    def test_the_first_publication_is_a_create_and_the_next_an_update(self):
        self.publish()
        self.assertEqual(self.posts().get().type, "Create")

        entry_add(lst=self.lst, work=self.other, by=self.alice)
        self.publish()

        act = self.posts().get()
        self.assertEqual((act.type, act.payload["type"]), ("Update", "Update"))
        self.assertEqual(act.payload["object"]["relatedWith"][0]["totalItems"], 2)

    def test_an_update_rewrites_the_same_row_under_a_new_activity_id(self):
        self.publish()
        first = self.posts().get()
        entry_add(lst=self.lst, work=self.other, by=self.alice)
        self.publish()

        second = self.posts().get()
        self.assertEqual(second.pk, first.pk)
        # The row keeps answering as the Create; the Update is a fragment of the note.
        self.assertEqual(second.ap_id, first.ap_id)
        note_id = second.payload["object"]["id"]
        self.assertTrue(second.payload["id"].startswith(f"{note_id}#updates/"))
        self.assertEqual(FediActivity.objects.count(), 1)

    def test_the_note_keeps_its_address_across_updates(self):
        self.publish()
        note_uuid = self.row(self.lst).fedi_note_uuid
        note_id = self.posts().get().payload["object"]["id"]
        for n in range(2):
            list_update(lst=self.row(self.lst), title=f"Ghibli {n}", description="")
            self.publish()

        self.assertEqual(self.row(self.lst).fedi_note_uuid, note_uuid)
        self.assertEqual(self.posts().get().payload["object"]["id"], note_id)

    def test_publishing_again_without_a_change_writes_nothing(self):
        self.publish()
        before = self.posts().get()

        status = self.publish(now=self.quiet() + timedelta(hours=1))

        self.assertEqual(status, UNCHANGED)
        after = self.posts().get()
        self.assertEqual((after.ap_id, after.updated_at), (before.ap_id, before.updated_at))

    def test_a_list_deleted_before_its_turn_publishes_nothing(self):
        when = self.quiet()
        list_delete(lst=self.lst)

        self.assertEqual(self.publish(now=when), GONE)
        self.assertFalse(FediActivity.objects.exists())

    def test_a_public_list_is_delivered_to_accepted_followers_only(self):
        carol = self.follower()
        self.follower(DAVE, state=FediFollower.PENDING)

        sent = self.sent(self.publish)

        self.assertEqual(sent, [carol.pk])
        self.assertEqual(
            list(FediDelivery.objects.values_list("follower__remote_actor_id", flat=True)),
            [CAROL],
        )

    def test_unlisted_and_followers_lists_are_delivered_to_accepted_followers(self):
        carol = self.follower()
        self.follower(DAVE, state=FediFollower.PENDING)
        for visibility in ("unlisted", "followers"):
            with self.subTest(visibility):
                lst = self.made(title=visibility, visibility=visibility)

                sent = self.sent(lambda lst=lst: self.publish(lst))

                self.assertEqual(sent, [carol.pk])
                self.assertEqual(self.row(lst).activity.visibility, visibility)

    def test_a_private_list_is_written_and_delivered_to_nobody(self):
        self.follower()
        lst = self.made(title="Mine", visibility="direct")

        sent = self.sent(lambda: self.publish(lst))

        self.assertEqual(sent, [])
        act = self.row(lst).activity
        self.assertEqual(act.visibility, "direct")
        self.assertEqual((act.payload["to"], act.payload["cc"]), ([], []))

    def test_federation_turned_off_writes_the_note_and_delivers_nothing(self):
        self.follower()
        profile = self.alice.userprofile
        profile.fedi_enabled = False
        profile.save()

        sent = self.sent(self.publish)

        self.assertEqual(sent, [])
        self.assertEqual(self.posts().get().pk, self.row(self.lst).activity_id)

    def test_an_owner_without_an_identity_is_left_for_later(self):
        with override_settings(ACTIVITYPUB_ENABLED=False):
            nobody = get_user_model().objects.create_user("nobody", password="pwd")
        lst = self.made(title="Nobody's", owner=nobody)

        self.assertEqual(self.publish(lst), NO_IDENTITY)
        row = self.row(lst)
        self.assertIsNone(row.note_updated_at)
        self.assertFalse(FediActivity.objects.exists())

    def test_an_inactive_owner_publishes_nothing(self):
        self.alice.is_active = False
        self.alice.save()

        self.assertEqual(self.publish(), OFF)
        self.assertFalse(FediActivity.objects.exists())
        self.assertIsNone(self.row(self.lst).note_updated_at)

    def test_activitypub_switched_off_touches_nothing(self):
        self.stilled(self.lst)
        before = self.row(self.lst)
        with override_settings(ACTIVITYPUB_ENABLED=False):
            self.assertEqual(self.publish(), OFF)
            self.assertEqual(publish_quiet_lists(), 0)

        after = self.row(self.lst)
        self.assertFalse(FediActivity.objects.exists())
        self.assertEqual(
            (after.updated_at, after.note_updated_at, after.activity_id),
            (before.updated_at, None, None),
        )

    def test_a_list_made_before_lists_federated_is_written_as_a_record(self):
        self.follower()
        List.objects.filter(pk=self.lst.pk).update(news=False)

        sent = self.sent(self.publish)

        self.assertEqual(sent, [])
        act = self.posts().get()
        self.assertTrue(act.backfilled)
        self.assertEqual(act.type, "Create")

    def test_its_first_change_after_deploy_is_delivered(self):
        carol = self.follower()
        List.objects.filter(pk=self.lst.pk).update(news=False)
        self.publish()
        entry_add(lst=self.lst, work=self.other, by=self.alice)

        sent = self.sent(self.publish)

        self.assertEqual(sent, [carol.pk])
        act = self.posts().get()
        self.assertFalse(act.backfilled)
        self.assertEqual(act.type, "Update")
        delivery = FediDelivery.objects.get(activity=act)
        with patch.object(fedi_tasks, "post_activity", return_value=Mock(status_code=202)) as post:
            fedi_tasks.deliver_activity(act.pk, carol.pk, delivery.pk)
        # Carol's server never had the post, and drops an Update naming one it does not hold.
        delivered = post.call_args.args[2]
        self.assertEqual(delivered["type"], "Create")
        self.assertEqual(delivered["object"]["relatedWith"][0]["totalItems"], 2)

    def test_a_change_made_before_its_first_publication_after_deploy_is_delivered(self):
        carol = self.follower()
        List.objects.filter(pk=self.lst.pk).update(news=False)
        entry_add(lst=self.lst, work=self.other, by=self.alice)

        sent = self.sent(self.publish)

        self.assertEqual(sent, [carol.pk])
        self.assertFalse(self.posts().get().backfilled)

    def test_a_list_made_since_is_news(self):
        carol = self.follower()
        self.assertTrue(self.row(self.lst).news)

        sent = self.sent(self.publish)

        self.assertEqual(sent, [carol.pk])
        self.assertFalse(self.posts().get().backfilled)

    def test_the_post_stands_where_the_list_was_made(self):
        made = self.row(self.lst).created_at - timedelta(days=200)
        List.objects.filter(pk=self.lst.pk).update(created_at=made)
        self.publish()
        entry_add(lst=self.lst, work=self.other, by=self.alice)
        self.publish()

        act = self.posts().get()
        self.assertEqual(act.created_at, made)
        self.assertEqual(act.payload["published"], ap_time(made))
        self.assertEqual(act.payload["object"]["published"], ap_time(made))


class SweepTests(ListsOnTheWire):
    def test_the_sweep_leaves_a_list_still_changing(self):
        still = self.made(title="Still")
        self.stilled(still)

        self.assertEqual(publish_quiet_lists(), 1)

        self.assertIsNotNone(self.row(still).activity_id)
        self.assertIsNone(self.row(self.lst).activity_id)

    def test_the_sweep_skips_owners_without_an_identity(self):
        with override_settings(ACTIVITYPUB_ENABLED=False):
            nobody = get_user_model().objects.create_user("nobody", password="pwd")
        theirs = self.made(title="Nobody's", owner=nobody)
        self.stilled(theirs)
        self.stilled(self.lst)

        self.assertEqual(publish_quiet_lists(), 1)
        self.assertIsNone(self.row(theirs).note_updated_at)
        self.assertNotIn(theirs.pk, lists_due(now=self.quiet(theirs), quiet=QUIET))

    def test_one_list_that_fails_does_not_hold_back_the_others(self):
        second = self.made(title="Second")
        self.stilled(self.lst, by=timedelta(minutes=3))
        self.stilled(second)
        real = list_notes.write_list_note
        calls = []

        def first_one_fails(**kwargs):
            calls.append(kwargs["header"].title)
            if len(calls) == 1:
                raise ValueError("cannot be written")
            return real(**kwargs)

        with (
            patch("lists.services.write_list_note", side_effect=first_one_fails),
            self.assertLogs("lists.tasks", "ERROR") as logged,
        ):
            self.assertEqual(publish_quiet_lists(), 1)

        self.assertEqual(calls, ["Ghibli", "Second"])
        self.assertIn(f"list_id={self.lst.pk}", logged.output[0])
        self.assertIsNone(self.row(self.lst).note_updated_at)
        self.assertIsNotNone(self.row(second).activity_id)

    def test_the_sweep_without_a_limit_writes_every_list_once(self):
        newer = [self.made(title=f"List {n}") for n in range(2)]
        self.stilled(self.lst, by=timedelta(minutes=5))
        for lst in newer:
            self.stilled(lst)

        self.assertEqual(publish_quiet_lists(limit=1), 1)
        self.assertIsNotNone(self.row(self.lst).activity_id)
        self.assertEqual(publish_quiet_lists(limit=None), 2)
        self.assertEqual(publish_quiet_lists(limit=None), 0)

        self.assertEqual(self.posts().count(), 3)
        self.assertEqual(
            sorted(self.posts().values_list("pk", flat=True)),
            sorted(List.objects.values_list("activity_id", flat=True)),
        )

    def test_a_changed_list_is_due_ahead_of_older_lists_already_published(self):
        older = self.made(title="Older")
        newest = self.made(title="Newest")
        for minutes, lst in enumerate((self.lst, older, newest)):
            self.stilled(lst, by=timedelta(minutes=5 - minutes))
        publish_quiet_lists(limit=None)
        entry_add(lst=newest, work=self.other, by=self.alice)
        self.stilled(newest)

        self.assertEqual(lists_due(now=timezone.now(), quiet=QUIET, limit=1), [newest.pk])
        self.assertEqual(publish_quiet_lists(limit=1), 1)
        self.assertEqual(self.row(newest).note_updated_at, self.row(newest).updated_at)

    def test_the_sweep_runs_on_a_clock_of_its_own(self):
        """Nothing queues a publication: a list goes out 50 to 80 seconds after it changed."""
        scheduled = settings.CELERY_BEAT_SCHEDULE["publish-quiet-lists"]

        self.assertEqual(scheduled["task"], publish_quiet_lists.name)
        self.assertLessEqual(scheduled["schedule"], 30)

    def test_no_list_write_queues_a_task(self):
        bob = a_member("bob")
        with (
            patch.object(Task, "apply_async") as queued,
            self.captureOnCommitCallbacks(execute=True),
        ):
            lst = self.made(title="Busy")
            entry, _ = entry_add(lst=lst, work=self.other, by=self.alice)
            entry_set_note(entry=entry, note="Second.")
            entry_move(entry=entry, direction="up")
            entry_remove(entry=entry)
            list_update(lst=lst, title="Busier", description="Yes.", visibility="unlisted")
            member, _ = member_share(lst=lst, user=bob, role="editor")
            member_remove(member=member)
            list_delete(lst=lst)

        queued.assert_not_called()


class PostLinkTests(ListsOnTheWire):
    """The list page's link to the post carrying the list, where its replies and reactions are."""

    def setUp(self):
        super().setUp()
        self.bob = a_member("bob")
        FediFollowing.objects.create(
            actor=self.bob.fediactor,
            remote_actor_id=self.alice.fediactor.actor_id,
            state=FediFollowing.ACCEPTED,
        )

    def published(self, visibility="public"):
        lst = self.made(visibility=visibility)
        self.publish(lst)
        return self.row(lst)

    def page(self, lst, user=None):
        if user is None:
            self.client.logout()
        else:
            self.client.force_login(user)
        response = self.client.get(reverse("list_detail", args=[lst.pk]))
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def page_queries(self, lst):
        with CaptureQueriesContext(connection) as queries:
            body = self.page(lst)
        return body, len(queries)

    def test_the_list_page_links_to_its_post_while_it_stands_at_no_extra_query(self):
        unpublished = self.made(title="Not yet")
        lst = self.published()
        link = f'href="{reverse("note_object", args=[lst.fedi_note_uuid])}"'
        self.page_queries(lst)

        body, published = self.page_queries(lst)
        bare, unannounced = self.page_queries(unpublished)

        self.assertIn(link, body)
        self.assertIn("Replies and reactions", body)
        self.assertNotIn("Replies and reactions", bare)
        self.assertEqual(published, unannounced)
        list_update(lst=lst, title=lst.title, description="", visibility="unlisted")
        self.assertNotIn("Replies and reactions", self.page(lst))
        gone = self.published()
        FediActivity.objects.filter(pk=gone.activity_id).delete()
        self.assertNotIn("Replies and reactions", self.page(gone))

    def test_the_link_to_a_followers_lists_post_is_offered_to_who_may_read_it(self):
        carol = a_member("carol")
        for visibility, readers, kept_out in (
            ("followers", (self.alice, self.bob), (carol,)),
            ("direct", (self.alice,), (self.bob, carol)),
        ):
            with self.subTest(visibility):
                lst = self.published(visibility)
                for member in (self.bob, carol):
                    ListMember.objects.create(list=lst, user=member, role=Role.VIEWER)
                for reader in readers:
                    self.assertIn("Replies and reactions", self.page(lst, reader), reader)
                for reader in kept_out:
                    self.assertNotIn("Replies and reactions", self.page(lst, reader), reader)
