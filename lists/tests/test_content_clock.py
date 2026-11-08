"""A list's clock moves when what it says changes, and only then."""

import importlib
from datetime import timedelta
from unittest import mock

from django.apps import apps
from django.contrib.auth.models import User
from django.db import connection, transaction
from django.db.models.deletion import Collector
from django.db.models.signals import post_delete, pre_delete
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from fedi.utils_actor import ensure_activitypub_identity
from lists import services
from lists.models import List, ListEntry, Visibility
from lists.services import (
    DOWN,
    UP,
    entry_add,
    entry_move,
    entry_remove,
    entry_set_note,
    list_create,
    member_remove,
    member_share,
)
from movies.models import Movie
from movies.services import merge_movies
from tv.models import TvShow


class ContentClockTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user("owner", password="pass-for-tests")
        ensure_activitypub_identity(cls.owner, expose=True)
        cls.friend = User.objects.create_user("friend", password="pass-for-tests")
        cls.film = Movie.objects.create(tmdb_id=129, title="Spirited Away")
        cls.other_film = Movie.objects.create(tmdb_id=128, title="Princess Mononoke")
        cls.series = TvShow.objects.create(tmdb_id=1396, title="Breaking Bad")

    def setUp(self):
        self.lst = List.objects.create(owner=self.owner, title="Ghibli")

    def clock(self, lst=None):
        return List.objects.values_list("updated_at", flat=True).get(pk=(lst or self.lst).pk)

    def on(self, work, lst=None):
        entry, _ = entry_add(lst=lst or self.lst, work=work, by=self.owner)
        return entry

    def edit(self, **posted):
        self.client.force_login(self.owner)
        form = {"title": "Ghibli", "description": "", "visibility": Visibility.PUBLIC}
        form.update(posted)
        response = self.client.post(reverse("list_edit", args=[self.lst.pk]), form)
        self.assertEqual(response.status_code, 302)

    def test_creating_a_list_starts_its_clock_after_its_creation(self):
        lst = list_create(owner=self.owner, title="Comfort", visibility=Visibility.PUBLIC)

        lst.refresh_from_db()
        self.assertGreater(lst.updated_at, lst.created_at)

    def test_a_new_list_and_its_first_title_are_written_together(self):
        lst = list_create(
            owner=self.owner,
            title="Comfort",
            visibility=Visibility.PUBLIC,
            first_work=self.film,
            by=self.owner,
        )
        entry = lst.entries.get()
        self.assertEqual((entry.movie, entry.added_by), (self.film, self.owner))
        self.assertGreater(self.clock(lst), entry.added_at)

        with (
            mock.patch.object(services, "entry_add", side_effect=RuntimeError),
            self.assertRaises(RuntimeError),
        ):
            list_create(
                owner=self.owner,
                title="Half made",
                visibility=Visibility.PUBLIC,
                first_work=self.film,
                by=self.owner,
            )
        self.assertFalse(List.objects.filter(title="Half made").exists())

    def test_adding_a_title_moves_the_clock(self):
        before = self.clock()

        self.on(self.film)

        self.assertGreater(self.clock(), before)

    def test_adding_a_title_already_there_leaves_the_clock(self):
        self.on(self.film)
        before = self.clock()

        entry, created = entry_add(lst=self.lst, work=self.film, by=self.owner)

        self.assertFalse(created)
        self.assertEqual(self.clock(), before)

    def test_taking_a_title_off_moves_the_clock(self):
        entry = self.on(self.film)
        before = self.clock()

        entry_remove(entry=entry)

        self.assertGreater(self.clock(), before)

    def test_writing_a_note_moves_the_clock(self):
        entry = self.on(self.film)
        before = self.clock()

        entry_set_note(entry=entry, note="The bathhouse.")

        self.assertGreater(self.clock(), before)
        entry.refresh_from_db()
        self.assertEqual(entry.note, "The bathhouse.")

    def test_saving_the_same_note_leaves_the_clock(self):
        entry = self.on(self.film)
        entry_set_note(entry=entry, note="The bathhouse.")
        before = self.clock()

        entry_set_note(entry=entry, note="  The bathhouse.  ")

        self.assertEqual(self.clock(), before)

    def test_moving_a_title_moves_the_clock(self):
        first = self.on(self.film)
        self.on(self.other_film)
        before = self.clock()

        entry_move(entry=first, direction=DOWN)

        self.assertGreater(self.clock(), before)

    def test_moving_the_first_title_up_leaves_the_clock(self):
        first = self.on(self.film)
        self.on(self.other_film)
        before = self.clock()

        entry_move(entry=first, direction=UP)

        self.assertEqual(self.clock(), before)

    def test_renaming_or_redescribing_through_the_form_moves_the_clock(self):
        for posted in ({"title": "Studio Ghibli"}, {"description": "Every one of them."}):
            with self.subTest(**posted):
                before = self.clock()

                self.edit(**posted)

                self.assertGreater(self.clock(), before)

    def test_saving_the_form_unchanged_leaves_the_clock(self):
        before = self.clock()

        self.edit()

        self.assertEqual(self.clock(), before)

    def test_text_kept_with_crlf_breaks_saved_unchanged_leaves_the_clock(self):
        # Browsers post a textarea with CRLF; a row stored as it was posted holds it.
        entry = self.on(self.film)
        List.objects.filter(pk=self.lst.pk).update(
            description="Slow ones.\r\nRainy days.", news=False
        )
        ListEntry.objects.filter(pk=entry.pk).update(note="The bathhouse.\r\nThe train.")
        before = self.clock()

        importlib.import_module(
            "lists.migrations.0005_one_line_break_in_what_was_typed"
        ).one_line_break(apps, None)
        self.edit(description="Slow ones.\r\nRainy days.")
        self.client.post(
            reverse("list_entry_note", args=[self.lst.pk, entry.pk]),
            {"note": "The bathhouse.\r\nThe train."},
        )

        self.assertEqual(self.clock(), before)
        lst = List.objects.get(pk=self.lst.pk)
        self.assertEqual((lst.description, lst.news), ("Slow ones.\nRainy days.", False))
        self.assertEqual(ListEntry.objects.get(pk=entry.pk).note, "The bathhouse.\nThe train.")

    def test_changing_who_reads_it_through_the_form_moves_the_clock(self):
        before = self.clock()

        self.edit(visibility=Visibility.FOLLOWERS)

        self.assertGreater(self.clock(), before)
        self.assertEqual(List.objects.get(pk=self.lst.pk).visibility, Visibility.FOLLOWERS)

    def test_sharing_and_unsharing_leave_the_clock(self):
        before = self.clock()

        member, _ = member_share(lst=self.lst, user=self.friend, role="editor")
        member_remove(member=member)

        self.assertEqual(self.clock(), before)

    def test_a_merged_film_moves_the_clock_of_every_list_holding_it(self):
        drop = Movie.objects.create(tmdb_id=9323, title="Spirited Away")
        both = List.objects.create(owner=self.owner, title="Both")
        neither = List.objects.create(owner=self.owner, title="Neither")
        self.on(drop)
        self.on(self.film, both)
        self.on(drop, both)
        self.on(self.other_film, neither)
        before = {lst.pk: self.clock(lst) for lst in (self.lst, both, neither)}

        merge_movies(keep=self.film, drop=drop)

        self.assertGreater(self.clock(), before[self.lst.pk])
        self.assertGreater(self.clock(both), before[both.pk])
        self.assertEqual(self.clock(neither), before[neither.pk])

    def test_a_film_deleted_from_the_catalogue_moves_the_clock_of_its_lists(self):
        other = List.objects.create(owner=self.owner, title="Other")
        self.on(self.film)
        self.on(self.other_film, other)
        before = (self.clock(), self.clock(other))

        self.film.delete()

        self.assertGreater(self.clock(), before[0])
        self.assertEqual(self.clock(other), before[1])
        self.assertFalse(self.lst.entries.exists())

    def test_a_series_deleted_from_the_catalogue_moves_the_clock_of_its_lists(self):
        other = List.objects.create(owner=self.owner, title="Other")
        self.on(self.series)
        self.on(self.film, other)
        before = (self.clock(), self.clock(other))

        self.series.delete()

        self.assertGreater(self.clock(), before[0])
        self.assertEqual(self.clock(other), before[1])

    def test_the_clock_never_steps_back_when_the_server_clock_does(self):
        ahead = timezone.now() + timedelta(hours=1)
        List.objects.filter(pk=self.lst.pk).update(updated_at=ahead)

        self.on(self.film)

        self.assertEqual(self.clock(), ahead + services.CLOCK_TICK)

    def test_a_list_entry_has_no_delete_receiver(self):
        self.assertFalse(pre_delete.has_listeners(ListEntry))
        self.assertFalse(post_delete.has_listeners(ListEntry))
        self.assertTrue(Collector(using="default").can_fast_delete(ListEntry.objects.all()))

    def test_every_write_locks_the_list_before_it_writes_an_entry(self):
        """The order that keeps two editors from deadlocking, checked where SQLite runs too."""
        first, second = self.on(self.film), self.on(self.series)
        writes = (
            ("note", lambda: entry_set_note(entry=first, note="Yes."), "UPDATE"),
            ("move", lambda: entry_move(entry=second, direction=UP), "UPDATE"),
            ("remove", lambda: entry_remove(entry=first), "DELETE FROM"),
            ("catalogue", self.series.delete, "DELETE FROM"),
        )
        for name, write, verb in writes:
            with self.subTest(name), CaptureQueriesContext(connection) as queries:
                write()
            statements = [query["sql"] for query in queries]
            locked = next(
                i
                for i, sql in enumerate(statements)
                if sql.startswith("SELECT") and 'FROM "lists_list" ' in sql
            )
            wrote = next(
                i for i, sql in enumerate(statements) if sql.startswith(f'{verb} "lists_listentry"')
            )
            self.assertLess(locked, wrote)

    def test_the_list_lock_joins_nothing(self):
        with transaction.atomic(), CaptureQueriesContext(connection) as queries:
            locked = services._locked(self.lst.pk)

        self.assertEqual(locked, self.lst)
        self.assertEqual(len(queries), 1)
        self.assertNotIn("JOIN", queries[0]["sql"].upper())
