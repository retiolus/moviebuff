"""What ``fedi.0081`` gives the peers' reviews already filed, and what it leaves alone."""

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase, tag

from moviebuff.testing import put_the_schema_back

BEFORE = [("fedi", "0080_remote_review_warning"), ("tv", "0034_remote_review_warning")]
AFTER = [("fedi", "0081_backfill_remote_review_warnings")]

BOB = "https://peer.example/users/bob"


@tag("slow")
class BackfillRemoteReviewWarningsTests(TransactionTestCase):
    def setUp(self):
        executor = MigrationExecutor(connection)
        executor.migrate(BEFORE)
        executor.loader.build_graph()
        self.old_apps = executor.loader.project_state(BEFORE).apps
        self.peer = self.old_apps.get_model("fedi", "FediRemoteActor").objects.create(
            id=BOB, username="bob", host="peer.example"
        )
        self.movie = self.old_apps.get_model("movies", "Movie").objects.create(
            tmdb_id=550, title="Fight Club", overview="", tmdb_poster_path=""
        )
        self.show = self.old_apps.get_model("tv", "TvShow").objects.create(
            tmdb_id=1396, title="Breaking Bad"
        )
        self.activities = 0

    def tearDown(self):
        put_the_schema_back()

    def carried(self, note_id, kind="Create", **obj):
        self.activities += 1
        self.old_apps.get_model("fedi", "FediRemoteActivity").objects.create(
            remote_actor_id=BOB,
            ap_id=f"{BOB}/activities/{self.activities}",
            type=kind,
            object_id=note_id,
            payload={"type": kind, "object": {"id": note_id, "type": "Note", **obj}},
        )

    def film_review(self, note_id):
        return self.old_apps.get_model("fedi", "FediRemoteReview").objects.create(
            ap_id=note_id, remote_actor_id=BOB, movie_id=self.movie.id, review="Tyler is him."
        )

    def series_review(self, note_id):
        return self.old_apps.get_model("tv", "FediRemoteTvReview").objects.create(
            ap_id=note_id, remote_actor_id=BOB, show_id=self.show.id, review="Walt!"
        )

    def warnings_after(self, *rows):
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(AFTER)
        return [type(row).objects.get(pk=row.pk).warning for row in rows]

    def test_a_review_whose_note_carried_a_warning_gets_it_as_text(self):
        film, series = self.film_review(f"{BOB}/notes/1"), self.series_review(f"{BOB}/notes/2")
        self.carried(f"{BOB}/notes/1", summary="Spoiler: <b>Fight&nbsp;Club</b>")
        self.carried(f"{BOB}/notes/2", summary="Spoiler: Breaking Bad S01E09")

        self.assertEqual(
            self.warnings_after(film, series),
            ["Spoiler: Fight Club", "Spoiler: Breaking Bad S01E09"],
        )

    def test_a_warning_lifted_by_a_later_edit_stays_lifted(self):
        film = self.film_review(f"{BOB}/notes/1")
        self.carried(f"{BOB}/notes/1", summary="Spoiler: Fight Club")
        self.carried(f"{BOB}/notes/1", kind="Update", summary=None)

        self.assertEqual(self.warnings_after(film), [""])

    def test_a_review_whose_note_carried_none_is_left_alone(self):
        film = self.film_review(f"{BOB}/notes/1")
        self.carried(f"{BOB}/notes/1", summary="")
        self.carried(f"{BOB}/notes/9", summary="Spoiler: something else")

        self.assertEqual(self.warnings_after(film), [""])
