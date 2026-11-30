"""A backfill that reads live models must not read a schema still being built."""

from importlib import import_module

from django.test import TestCase

from tv.models import TvWatchSession

# Every migration in this app that imports the live models rather than a
# historical one. Each is exposed to the same thing, so each is checked.
BACKFILLS = (
    "0017_evenings_say_which_episodes",
    "0018_evenings_say_which_season",
)


class LiveModelBackfillTests(TestCase):
    def test_a_database_with_nothing_to_restate_never_reaches_the_catalogue(self):
        self.assertFalse(TvWatchSession.objects.exists())

        for name in BACKFILLS:
            module = import_module(f"tv.migrations.{name}")
            backfill = next(
                value
                for key, value in vars(module).items()
                if key.startswith("say_") and callable(value)
            )
            with self.subTest(migration=name), self.assertNumQueries(1) as captured:
                backfill(None, None)
            asked = captured.captured_queries[0]["sql"]
            self.assertIn("tv_tvwatchsession", asked)
            self.assertNotIn("tv_tvshow", asked)
