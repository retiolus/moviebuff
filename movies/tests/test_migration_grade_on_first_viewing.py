"""``movies.0040`` moves a film's grade onto the member's first viewing of it.

The dev mirror applies a migration within seconds of it being written, so the data
step is exercised here against rows, not only against the empty database the rest
of the suite migrates.
"""

import datetime

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase, tag
from django.utils import timezone

from moviebuff.testing import put_the_schema_back

BEFORE = ("movies", "0039_remember_viewings_taken_back")
AFTER = ("movies", "0040_grade_on_the_first_viewing")


@tag("slow")
class GradeOnTheFirstViewingMigrationTests(TransactionTestCase):
    def setUp(self):
        executor = MigrationExecutor(connection)
        executor.migrate([BEFORE])
        executor.loader.build_graph()
        self.old = executor.loader.project_state([BEFORE]).apps
        self.addCleanup(self._restore)

    def _restore(self):
        put_the_schema_back()

    def _migrate(self):
        executor = MigrationExecutor(connection)
        executor.migrate([AFTER])
        executor.loader.build_graph()
        return executor.loader.project_state([AFTER]).apps.get_model("movies", "Watched")

    def test_the_grade_of_the_latest_graded_viewing_goes_whole_to_the_first(self):
        User = self.old.get_model("auth", "User")
        Movie = self.old.get_model("movies", "Movie")
        Watched = self.old.get_model("movies", "Watched")
        user = User.objects.create(username="mira")
        movie = Movie.objects.create(title="Alien", overview="", tmdb_poster_path="")
        now = timezone.now()

        def viewing(days_ago, **grade):
            day = now - datetime.timedelta(days=days_ago)
            return Watched.objects.create(user=user, movie=movie, watched_date=day, **grade)

        first = viewing(900)
        reviewed = viewing(600, rating=5.0, review="A masterpiece.", spoiler=True)
        latest = viewing(10, rating=2.0)
        taken_back = viewing(5, rating=1.0, removed_at=now)

        after = self._migrate()

        def grade(row):
            row = after.objects.get(pk=row.pk)
            return row.rating, row.review, row.spoiler

        self.assertEqual(grade(first), (2.0, "", False))
        self.assertEqual(grade(reviewed), (None, "", False))
        self.assertEqual(grade(latest), (None, "", False))
        self.assertEqual(grade(taken_back), (1.0, "", False))
