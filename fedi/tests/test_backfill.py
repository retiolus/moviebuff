"""Writing a member's past without announcing it."""

import datetime
import importlib
import re
from datetime import timedelta
from unittest.mock import patch

from django.apps import apps
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from fedi import tasks
from fedi.models import FediActivity, FediDelivery, FediFollower, FediReach, FediRemoteActor
from fedi.services.list_notes import ListHeader, write_list_note
from fedi.views import TIMELINE_PAGE_SIZE
from moviebuff.viewing_dates import Precision, recorded_on
from movies.models import Movie
from movies.publishing import publish_viewing
from movies.tests.factories import corrected, destroyed, logged, shelved


def a_note(actor, *, note_id="https://example.test/notes/1"):
    return {
        "id": "https://example.test/activities/1",
        "type": "Create",
        "actor": actor.actor_id,
        "object": {"id": note_id, "type": "Note", "content": "Watched something"},
    }


class DeliveryTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("member", password="x")
        cls.actor = cls.user.fediactor
        FediFollower.objects.create(
            actor=cls.actor,
            remote_actor_id="https://peer.test/users/other",
            inbox="https://peer.test/users/other/inbox",
            state=FediFollower.ACCEPTED,
        )
        cls.movie = Movie.objects.create(tmdb_id=1, title="Heat", overview="", tmdb_poster_path="")

    def test_a_viewing_logged_by_hand_is_delivered(self):
        # The fanout is queued on commit, which a test transaction never reaches
        # on its own — without this the muted case below would pass vacuously.
        with self.captureOnCommitCallbacks(execute=True):
            logged(user=self.user, movie=self.movie, watched_date=timezone.now())

        self.assertTrue(FediDelivery.objects.exists())

    def test_a_viewing_written_by_an_import_reaches_nobody(self):
        with self.captureOnCommitCallbacks(execute=True):
            entry = logged(
                user=self.user, movie=self.movie, watched_date=timezone.now(), sent=False
            )

        self.assertIsNotNone(entry.activity)
        self.assertTrue(entry.ap_object_id)
        self.assertFalse(FediDelivery.objects.exists())

    def test_it_is_not_delivered_by_a_later_edit_either(self):
        entry = logged(user=self.user, movie=self.movie, watched_date=timezone.now(), sent=False)

        # The mark is on the note, not on the moment: a later correction is still not an
        # announcement.
        with self.captureOnCommitCallbacks(execute=True):
            corrected(entry, rating=4.0)

        self.assertFalse(FediDelivery.objects.exists())

    def test_taking_an_imported_viewing_back_is_announced(self):
        entry = logged(user=self.user, movie=self.movie, watched_date=timezone.now(), sent=False)
        note_id = entry.ap_object_id

        with self.captureOnCommitCallbacks(execute=True):
            destroyed(entry)

        # Only this half of an imported note travels: a peer reads the outbox and holds it, and
        # nothing else tells it the viewing is gone.
        delivery = FediDelivery.objects.get()
        self.assertEqual(delivery.activity.type, "Delete")
        self.assertEqual(delivery.activity.payload["object"]["id"], note_id)


class TimelineTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("member", password="x")
        cls.movie = Movie.objects.create(
            tmdb_id=2, title="Solaris", overview="", tmdb_poster_path=""
        )

    def test_an_import_does_not_fill_this_servers_public_feed(self):
        logged(user=self.user, movie=self.movie, watched_date=timezone.now(), sent=False)

        response = self.client.get(reverse("local_timeline"))

        self.assertNotContains(response, "Solaris")

    def test_a_viewing_logged_by_hand_is_on_it(self):
        logged(user=self.user, movie=self.movie, watched_date=timezone.now())

        response = self.client.get(reverse("local_timeline"))

        self.assertContains(response, "Solaris")

    def test_the_members_own_page_still_shows_what_was_imported(self):
        logged(user=self.user, movie=self.movie, watched_date=timezone.now(), sent=False)

        response = self.client.get(reverse("actor", args=[self.user.username]) + "?tab=activity")

        self.assertContains(response, "Solaris")

    def test_the_members_page_shows_each_record_of_the_past_where_it_happened(self):
        def day(year):
            return timezone.make_aware(datetime.datetime(year, 6, 1, 20, 30))

        logged(user=self.user, movie=self.movie, watched_precision=Precision.UNKNOWN, sent=False)
        for title, year in (("Alien", 2011), ("Brazil", 2019), ("Cube", 2015)):
            movie = Movie.objects.create(tmdb_id=year, title=title, overview="")
            logged(user=self.user, movie=movie, watched_date=day(year), sent=False)
        # A catch-up logged by hand goes to nobody either, and stands where it was seen.
        dune = Movie.objects.create(tmdb_id=3, title="Dune", overview="")
        logged(user=self.user, movie=dune, watched_date=day(2017))
        eraserhead = Movie.objects.create(tmdb_id=4, title="Eraserhead", overview="")
        with recorded_on(datetime.date(2013, 3, 3)):
            shelved(self.user, eraserhead, sent=False)
        fargo = Movie.objects.create(tmdb_id=5, title="Fargo", overview="")
        logged(user=self.user, movie=fargo, watched_date=timezone.now())

        response = self.client.get(reverse("actor", args=[self.user.username]) + "?tab=activity")

        page = response.content.decode()
        shown = sorted(
            ("Solaris", "Alien", "Brazil", "Cube", "Dune", "Eraserhead", "Fargo"), key=page.index
        )
        # Solaris was imported undated: it stands when it was imported, before Fargo was logged.
        self.assertEqual(
            shown, ["Fargo", "Solaris", "Brazil", "Dune", "Cube", "Eraserhead", "Alien"]
        )

    def test_a_record_that_became_news_stands_when_it_was_written(self):
        old = timezone.now() - timedelta(days=4000)
        entry = logged(user=self.user, movie=self.movie, watched_date=old, sent=False)
        self.assertEqual(entry.activity.stands_at, old)

        entry.review = "Seen again in my head."
        entry.save(update_fields=["review"])
        publish_viewing(entry, sent=False, news=True)

        entry.activity.refresh_from_db()
        self.assertFalse(entry.activity.backfilled)
        self.assertIsNone(entry.activity.stands_at)

    def test_records_of_one_day_are_paged_newest_written_first_without_a_repeat(self):
        seen = timezone.now() - timedelta(days=400)
        notes = []
        for number in range(TIMELINE_PAGE_SIZE + 5):
            movie = Movie.objects.create(tmdb_id=100 + number, title=f"M{number}", overview="")
            entry = logged(user=self.user, movie=movie, watched_date=seen, sent=False)
            notes.append(entry.activity.object_id)
            # Written later yet stamped earlier: only the pk keeps ties in one order.
            FediActivity.objects.filter(pk=entry.activity_id).update(
                created_at=seen - timedelta(seconds=number)
            )
        url = reverse("actor", args=[self.user.username]) + "?tab=activity"

        keys = []
        for page in (1, 2):
            response = self.client.get(url, {"page": page}, headers={"HX-Request": "true"})
            keys += re.findall(r'data-item-key="([^"]+)"', response.content.decode())

        self.assertEqual(keys, notes[::-1])

    def test_a_record_whose_day_seen_is_taken_off_falls_back_on_its_source_s_day(self):
        given = datetime.date(2020, 2, 2)
        with recorded_on(given):
            entry = logged(
                user=self.user,
                movie=self.movie,
                watched_date=timezone.now() - timedelta(days=900),
                sent=False,
            )
        entry.watched_date, entry.watched_precision = None, Precision.UNKNOWN
        entry.save(update_fields=["watched_date", "watched_precision"])

        publish_viewing(entry, sent=False)

        entry.activity.refresh_from_db()
        self.assertEqual(timezone.localdate(entry.activity.stands_at), given)

    def test_a_record_rewritten_in_place_takes_the_source_s_day_it_lacked(self):
        entry = logged(
            user=self.user, movie=self.movie, watched_precision=Precision.UNKNOWN, sent=False
        )
        given = datetime.date(2020, 2, 2)
        entry.rating = 4.0
        entry.save(update_fields=["rating"])

        with recorded_on(given):
            publish_viewing(entry, sent=False, quiet=True)

        entry.activity.refresh_from_db()
        self.assertEqual(timezone.localdate(entry.activity.stands_at), given)

    def test_a_record_published_anew_for_other_readers_keeps_its_source_s_day(self):
        given = datetime.date(2020, 2, 2)
        with recorded_on(given):
            entry = logged(
                user=self.user,
                movie=self.movie,
                watched_precision=Precision.UNKNOWN,
                sent=False,
            )
        first = entry.activity
        entry.visibility = "followers"
        entry.save(update_fields=["visibility"])

        publish_viewing(entry, sent=False)

        entry.refresh_from_db()
        self.assertNotEqual(entry.activity_id, first.pk)
        self.assertTrue(entry.activity.backfilled)
        self.assertEqual(timezone.localdate(entry.activity.stands_at), given)

    def test_the_outbox_still_publishes_it(self):
        logged(user=self.user, movie=self.movie, watched_date=timezone.now(), sent=False)

        response = self.client.get(
            reverse("outbox", args=[self.user.username]) + "?page=1",
            headers={"accept": "application/activity+json"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()["orderedItems"]), 1)


class StandWhereSeenMigrationTests(TestCase):
    """Notes backfilled before ``stands_at`` existed stand on the day they say was seen."""

    def test_a_dated_record_is_moved_and_an_undated_one_or_news_is_left(self):
        user = get_user_model().objects.create_user("member", password="x")
        seen = timezone.now() - timedelta(days=900)
        rows = {}
        for title, sent, when in (("Heat", False, seen), ("Ran", False, None), ("Up", True, seen)):
            movie = Movie.objects.create(tmdb_id=len(rows) + 1, title=title, overview="")
            precision = Precision.DAY if when else Precision.UNKNOWN
            rows[title] = logged(
                user=user, movie=movie, watched_date=when, watched_precision=precision, sent=sent
            ).activity
        FediActivity.objects.update(stands_at=None)
        migration = importlib.import_module(
            "fedi.migrations.0085_stand_backfilled_notes_where_seen"
        )

        migration.stand_where_seen(apps, None)
        migration.stand_where_seen(apps, None)

        stands = dict(FediActivity.objects.values_list("pk", "stands_at"))
        self.assertEqual(stands[rows["Heat"].pk], seen)
        self.assertIsNone(stands[rows["Ran"].pk])
        self.assertIsNone(stands[rows["Up"].pk])


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class ANewFollowerGetsEveryListTests(TestCase):
    """A list's post is dated by the list, so the newest posts may leave it out."""

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("member", password="x")
        profile = cls.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        cls.actor = cls.user.fediactor
        cls.follower = FediFollower.objects.create(
            actor=cls.actor,
            remote_actor_id="https://peer.test/users/other",
            inbox="https://peer.test/users/other/inbox",
            state=FediFollower.ACCEPTED,
        )
        cls.peer = FediRemoteActor.objects.create(
            id=cls.follower.remote_actor_id, username="other", host="peer.test", is_catalogue=True
        )
        cls.long_ago = timezone.now() - timedelta(days=200)

    def a_list(self, number, *, made, visibility="public", announce=True):
        header = ListHeader(
            url=f"https://example.com/lists/{number}/",
            items_url=f"https://example.com/lists/{number}/items",
            title=f"List {number}",
            description="",
            visibility=visibility,
            created_at=made,
            updated_at=made,
        )
        act, _ = write_list_note(
            owner=self.user,
            header=header,
            works=[],
            activity=None,
            note_uuid=None,
            announce=announce,
        )
        return act

    def catch_up(self):
        with patch.object(tasks.deliver_activity, "apply_async") as queued:
            tasks.backfill_posts(self.follower.id)
        return [c.kwargs["args"][0] for c in queued.mock_calls]

    def test_what_the_follower_s_server_already_holds_is_not_sent_again(self):
        held, edited, new = (self.a_list(n, made=self.long_ago) for n in (1, 2, 3))
        FediReach.objects.create(activity=held, server="peer.test")
        FediReach.objects.create(activity=edited, server="peer.test")
        FediReach.objects.create(activity=new, server="elsewhere.test")
        # Edited since that server last had it: its copy is out of date.
        FediActivity.objects.filter(pk=edited.pk).update(
            updated_at=timezone.now() + timedelta(minutes=1)
        )

        self.assertCountEqual(self.catch_up(), [edited.id, new.id])

    def test_the_sends_are_spaced_in_the_broker_without_holding_the_worker(self):
        for number in range(3):
            self.a_list(number, made=self.long_ago)

        with (
            patch.object(tasks.deliver_activity, "apply_async") as queued,
            patch.object(tasks.time, "sleep") as slept,
        ):
            tasks.backfill_posts(self.follower.id)

        slept.assert_not_called()
        countdowns = [c.kwargs.get("countdown") for c in queued.mock_calls]
        self.assertEqual(countdowns, [0, tasks.CATCH_UP_SPACING_S, 2 * tasks.CATCH_UP_SPACING_S])

    def test_a_new_follower_is_sent_every_list_whatever_its_age(self):
        old = self.a_list(1, made=self.long_ago)
        record = self.a_list(2, made=self.long_ago, announce=False)
        for_followers = self.a_list(3, made=self.long_ago, visibility="followers")
        self.a_list(4, made=self.long_ago, visibility="direct")
        withdrawn = self.a_list(5, made=self.long_ago)
        FediActivity.objects.filter(pk=withdrawn.pk).update(deleted_at=timezone.now())

        sent = self.catch_up()

        self.assertTrue(record.backfilled)
        self.assertCountEqual(sent, [old.id, record.id, for_followers.id])

    def test_a_follower_on_a_server_that_reads_no_entries_is_sent_nothing(self):
        self.a_list(1, made=timezone.now())
        FediRemoteActor.objects.filter(pk=self.peer.pk).update(is_catalogue=False)

        self.assertEqual(self.catch_up(), [])

    def test_a_member_with_federation_off_sends_a_new_follower_nothing(self):
        self.a_list(1, made=timezone.now(), visibility="followers")
        profile = self.user.userprofile
        profile.fedi_enabled = False
        profile.save()

        self.assertEqual(self.catch_up(), [])

    def test_a_server_with_federation_off_sends_a_new_follower_nothing(self):
        self.a_list(1, made=timezone.now())

        with override_settings(ACTIVITYPUB_ENABLED=False):
            self.assertEqual(self.catch_up(), [])

    def test_the_slots_past_the_newest_posts_are_for_lists_only(self):
        movie = Movie.objects.create(tmdb_id=1, title="Heat", overview="", tmdb_poster_path="")
        logged(user=self.user, movie=movie, watched_date=self.long_ago)
        entry = FediActivity.objects.get(actor=self.actor, action="watched")
        FediActivity.objects.filter(pk=entry.pk).update(created_at=self.long_ago)
        listed = self.a_list(1, made=self.long_ago)

        self.assertEqual(self.catch_up(), [listed.id])

    def test_a_list_among_the_newest_posts_is_sent_once(self):
        recent = self.a_list(1, made=timezone.now())

        self.assertEqual(self.catch_up(), [recent.id])

    def test_at_most_fifty_lists_are_sent_most_recently_changed_first(self):
        movie = Movie.objects.create(tmdb_id=1, title="Heat", overview="", tmdb_poster_path="")
        logged(user=self.user, movie=movie, watched_date=timezone.now())
        entry = FediActivity.objects.get(actor=self.actor, action="watched")
        lists = []
        for number in range(tasks.LISTS_IN_CATCH_UP + 2):
            act = self.a_list(number, made=self.long_ago)
            changed = self.long_ago + timedelta(days=number % 7, minutes=number)
            FediActivity.objects.filter(pk=act.pk).update(updated_at=changed)
            lists.append((changed, act.id))
        changed_first = [act_id for _, act_id in sorted(lists, reverse=True)]

        sent = self.catch_up()

        self.assertEqual(sent, [entry.id, *changed_first[: tasks.LISTS_IN_CATCH_UP]])
