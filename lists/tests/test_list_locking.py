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
from django.test import TransactionTestCase

from lists import services
from lists.models import List, ListEntry
from lists.services import DOWN, entry_add, entry_move, entry_remove
from movies.models import Movie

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

    def race(self, other_write):
        """Reorder the list while ``other_write`` runs, and return what either raised."""
        holding = threading.Event()
        raised = []

        def reorder():
            try:
                with transaction.atomic():
                    services._locked(self.lst.pk)
                    holding.set()
                    time.sleep(HEAD_START)
                    entry_move(entry=self.first, direction=DOWN)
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

        threads = [threading.Thread(target=reorder), threading.Thread(target=other)]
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
