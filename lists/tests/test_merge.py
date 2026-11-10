"""A film merged into another keeps its place on every list."""

from django.contrib.auth.models import User
from django.test import TestCase

from lists.models import List, ListEntry
from movies.models import Movie
from movies.services import merge_movies


class MergedFilmOnListsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.keep = Movie.objects.create(title="Ghost in the Shell")
        cls.drop = Movie.objects.create(tmdb_id=9323, title="Ghost in the Shell")
        cls.ana = User.objects.create(username="ana")

    def test_the_entry_moves_to_the_surviving_film(self):
        lst = List.objects.create(owner=self.ana, title="Anime")
        ListEntry.objects.create(list=lst, movie=self.drop, note="The original")

        merge_movies(keep=self.keep, drop=self.drop)

        entry = ListEntry.objects.get()
        self.assertEqual(entry.movie, self.keep)
        self.assertEqual(entry.note, "The original")

    def test_a_list_holding_both_keeps_one_entry_and_the_note(self):
        lst = List.objects.create(owner=self.ana, title="Anime")
        kept = ListEntry.objects.create(list=lst, movie=self.keep, position=0)
        ListEntry.objects.create(list=lst, movie=self.drop, position=1, note="Watch dubbed")

        merge_movies(keep=self.keep, drop=self.drop)

        self.assertEqual(list(ListEntry.objects.values_list("pk", flat=True)), [kept.pk])
        kept.refresh_from_db()
        self.assertEqual(kept.note, "Watch dubbed")

    def test_two_lists_each_keep_their_entry(self):
        first = List.objects.create(owner=self.ana, title="Anime")
        second = List.objects.create(owner=self.ana, title="Rewatch")
        ListEntry.objects.create(list=first, movie=self.keep)
        ListEntry.objects.create(list=second, movie=self.drop)

        merge_movies(keep=self.keep, drop=self.drop)

        self.assertEqual(ListEntry.objects.filter(movie=self.keep).count(), 2)
