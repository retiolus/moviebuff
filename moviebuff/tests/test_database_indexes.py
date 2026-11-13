"""Indexes that cost room and writes and serve no lookup another index does not."""

from django.db import connection
from django.test import TestCase


def _indexes(table: str) -> dict[str, str]:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = 'public'"
            " AND tablename = %s",
            [table],
        )
        return dict(cursor.fetchall())


class DuplicateIndexTests(TestCase):
    def test_no_table_holds_two_indexes_alike(self):
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT tablename, array_agg(indexname ORDER BY indexname)"
                " FROM pg_indexes WHERE schemaname = 'public'"
                " GROUP BY tablename, split_part(indexdef, ' ON ', 2)"
                " HAVING count(*) > 1"
            )
            alike = cursor.fetchall()

        self.assertEqual(alike, [])

    def test_a_credit_is_found_by_its_subject_through_its_unique_index_alone(self):
        indexes = _indexes("people_credit")

        for subject in ("movie", "show", "season", "episode"):
            with self.subTest(subject=subject):
                leading = [
                    name
                    for name, definition in indexes.items()
                    if f"btree ({subject}_id" in definition
                ]
                self.assertEqual(leading, [f"uniq_credit_per_{subject}"])
        # Nothing else leads with the person: a filmography is read through it.
        self.assertTrue(any("btree (person_id)" in definition for definition in indexes.values()))
