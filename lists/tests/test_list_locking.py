"""Two writers on one list at once take its locks in one order, and neither waits forever.

One connection cannot stage this: each test opens two, holds the list in the
first, and lets the second start its write before the first finishes. Only
PostgreSQL takes row locks; SQLite locks the whole database, and the guard in
``test_content_clock`` checks there that the lock joins nothing.
"""

import threading
import time
from unittest import skipUnless

from django.contrib.auth.models import User
from django.db import connection, connections, transaction
from django.db.models.signals import pre_delete
from django.test import TransactionTestCase

from fedi.models import FediActivity
from lists import services
from lists.models import List, ListEntry
from lists.services import (
    DOWN,
    GONE,
    PUBLISHED,
    QUIET,
    entry_add,
    entry_move,
    entry_remove,
    list_delete,
    list_publish,
    list_update,
)
from movies.models import Movie
from users.services import erase_account

# Long enough for the second writer to reach the statement that waits.
HEAD_START = 0.5


@skipUnless(connection.features.has_select_for_update, "row locks are PostgreSQL's")
class TwoWritersOnOneListTests(TransactionTestCase):
    def setUp(self):
        self.owner = User.objects.create_user("owner", password="pass-for-tests")
        self.film = Movie.objects.create(tmdb_id=129, title="Spirited Away")
        self.other_film = Movie.objects.create(tmdb_id=128, title="Princess Mononoke")
        self.lst = List.objects.create(owner=self.owner, title="Ghibli")
        self.first, _ = entry_add(lst=self.lst, work=self.film, by=self.owner)
        self.second, _ = entry_add(lst=self.lst, work=self.other_film, by=self.owner)

    def race(self, other_write, *, first_write=None):
        """Run ``first_write`` holding the list while ``other_write`` runs; return what raised.

        ``first_write`` reorders the list unless another is given.
        """
        holding = threading.Event()
        raised = []

        def reorder():
            entry_move(entry=self.first, direction=DOWN)

        def first():
            try:
                with transaction.atomic():
                    services._locked(self.lst.pk)
                    holding.set()
                    time.sleep(HEAD_START)
                    (first_write or reorder)()
            except Exception as error:  # noqa: BLE001 — reported, not swallowed
                raised.append(error)
            finally:
                holding.set()
                connections.close_all()

        def other():
            try:
                holding.wait(timeout=5)
                other_write()
            except Exception as error:  # noqa: BLE001 — reported, not swallowed
                raised.append(error)
            finally:
                connections.close_all()

        threads = [threading.Thread(target=first), threading.Thread(target=other)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        return [str(error) for error in raised]

    def test_removing_a_title_while_another_editor_moves_one_does_not_deadlock(self):
        before = List.objects.get(pk=self.lst.pk).updated_at

        raised = self.race(lambda: entry_remove(entry=self.second))

        self.assertEqual(raised, [])
        self.assertEqual(list(ListEntry.objects.values_list("movie", flat=True)), [self.film.pk])
        self.assertGreater(List.objects.get(pk=self.lst.pk).updated_at, before)

    def test_deleting_a_film_while_its_list_is_reordered_does_not_deadlock(self):
        before = List.objects.get(pk=self.lst.pk).updated_at

        raised = self.race(lambda: Movie.objects.get(pk=self.other_film.pk).delete())

        self.assertEqual(raised, [])
        self.assertEqual(list(ListEntry.objects.values_list("movie", flat=True)), [self.film.pk])
        self.assertGreater(List.objects.get(pk=self.lst.pk).updated_at, before)

    def publication(self, stale):
        """Return a write that publishes the list as the sweep does, quiet since ``stale``."""

        def publish():
            status = list_publish(list_id=self.lst.pk, now=stale.updated_at + QUIET)
            self.assertEqual(status, PUBLISHED)

        return publish

    # The page asking for the deletion or the narrowing read the list before the
    # publication committed, so the post it holds is not the one standing when its turn comes.
    def test_a_deletion_waiting_on_a_publication_withdraws_what_it_wrote(self):
        stale = List.objects.get(pk=self.lst.pk)

        raised = self.race(lambda: list_delete(lst=stale), first_write=self.publication(stale))

        self.assertEqual(raised, [])
        self.assertFalse(List.objects.filter(pk=self.lst.pk).exists())
        withdrawn = FediActivity.objects.get()
        self.assertEqual(withdrawn.type, "Delete")
        self.assertIsNotNone(withdrawn.deleted_at)

    def test_a_narrowing_waiting_on_a_publication_withdraws_what_it_wrote(self):
        stale = List.objects.get(pk=self.lst.pk)

        raised = self.race(
            lambda: list_update(lst=stale, title="Ghibli", description="", visibility="followers"),
            first_write=self.publication(stale),
        )

        self.assertEqual(raised, [])
        withdrawn = FediActivity.objects.get()
        self.assertEqual(withdrawn.type, "Delete")
        row = List.objects.get(pk=self.lst.pk)
        self.assertEqual(
            (row.visibility, row.activity_id, row.fedi_note_uuid), ("followers", None, None)
        )

    def test_erasing_the_owner_while_the_sweep_publishes_a_list_erases_it(self):
        stale = List.objects.get(pk=self.lst.pk)
        published = []

        def sweep():
            try:
                published.append(list_publish(list_id=self.lst.pk, now=stale.updated_at + QUIET))
            finally:
                connections.close_all()

        sweeping = threading.Thread(target=sweep)

        def between_collecting_and_deleting(sender, instance, **kwargs):
            sweeping.start()
            sweeping.join(timeout=HEAD_START)

        pre_delete.connect(between_collecting_and_deleting, sender=User)
        try:
            erase_account(User.objects.get(pk=self.owner.pk))
        finally:
            pre_delete.disconnect(between_collecting_and_deleting, sender=User)
            sweeping.join(timeout=30)

        self.assertFalse(User.objects.filter(pk=self.owner.pk).exists())
        self.assertEqual(published, [GONE])
        self.assertFalse(FediActivity.objects.exists())
