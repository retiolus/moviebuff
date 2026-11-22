"""Reviews an earlier import cut short come back whole, and only those."""

import datetime
import io
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from fedi.models import FediActivity
from imports.models import ImportItem, ImportJob
from movies.models import Movie, Watched
from movies.publishing import publish_viewing
from tv.models import TvEpisode, TvSeason, TvShow, TvWatch
from tv.services.viewings import set_watched

LETTERBOXD = "<i>Parasite</i> is " + "sharp " * 150 + "<br />\r\nThe end."
WHOLE = "Parasite is " + ("sharp " * 150).rstrip() + "\n\nThe end."
SERIES = "Eerie. " * 400


def restored(*options) -> str:
    out = io.StringIO()
    with (
        patch("fedi.services.entry_notes.enqueue_fanout") as fanout,
        patch("fedi.services.notes.enqueue_fanout") as withdrawal,
    ):
        call_command("restore_cut_reviews", *options, stdout=out)
    fanout.assert_not_called()
    withdrawal.assert_not_called()
    return out.getvalue()


class CutReviewTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("member", password="x")
        cls.movie = Movie.objects.create(
            tmdb_id=496243, title="Parasite", overview="", tmdb_poster_path=""
        )
        cls.show = TvShow.objects.create(tmdb_id=95479, title="Jujutsu Kaisen")
        cls.season = TvSeason.objects.create(show=cls.show, season_number=1, episode_count=1)
        cls.episode = TvEpisode.objects.create(season=cls.season, episode_number=1)

    def setUp(self):
        self.viewing = Watched.objects.create(
            user=self.user,
            movie=self.movie,
            watched_date=timezone.make_aware(datetime.datetime(2019, 12, 1)),
            review=LETTERBOXD[:500],
            source="letterboxd",
        )
        with self.captureOnCommitCallbacks(execute=True):
            publish_viewing(self.viewing, sent=False, quiet=True)
        self.item("letterboxd", movie=self.movie, review=LETTERBOXD)

    def item(self, source, **fields):
        job = ImportJob.objects.create(user=self.user, source=source, state=ImportJob.DONE, total=1)
        return ImportItem.objects.create(
            job=job,
            source_ref=f"{source}-{ImportItem.objects.count()}",
            kind="movie" if "movie" in fields else "tv",
            title="A title",
            shelf="watched",
            state=ImportItem.APPLIED,
            selected=True,
            **fields,
        )

    def test_a_film_review_cut_by_an_import_comes_back_whole_and_reaches_nobody(self):
        restored()

        self.viewing.refresh_from_db()
        self.assertEqual(self.viewing.review, WHOLE)
        self.assertEqual(self.viewing.activity.payload["object"]["review"], WHOLE)
        self.assertTrue(self.viewing.activity.backfilled)

    def test_a_series_review_cut_at_two_thousand_comes_back_whole(self):
        with self.captureOnCommitCallbacks(execute=True):
            set_watched(
                self.user,
                self.season,
                episodes_watched=[self.episode],
                review=SERIES[:2000],
                sent=False,
                quiet=True,
            )
        self.item("mal", show=self.show, season=self.season, review=SERIES)

        restored()

        watch = TvWatch.objects.get(user=self.user, season=self.season)
        self.assertEqual(watch.review, SERIES.strip())

    def test_a_post_already_sent_is_rewritten_in_place_and_sent_to_nobody(self):
        FediActivity.objects.filter(pk=self.viewing.activity_id).update(backfilled=False)

        restored()

        self.viewing.refresh_from_db()
        self.assertEqual(self.viewing.review, WHOLE)
        self.assertEqual(self.viewing.activity.type, "Update")
        self.assertFalse(self.viewing.activity.backfilled)

    def test_a_post_the_member_deleted_stays_deleted(self):
        FediActivity.objects.filter(pk=self.viewing.activity_id).update(deleted_at=timezone.now())

        self.assertIn("0 imported reviews", restored())

        self.viewing.refresh_from_db()
        self.assertEqual(self.viewing.review, LETTERBOXD[:500])
        self.assertIsNotNone(self.viewing.activity.deleted_at)

    def test_a_short_review_left_in_html_reads_as_plain_text(self):
        Watched.objects.filter(pk=self.viewing.pk).update(review="<i>Short</i> one.")
        ImportItem.objects.update(review="<i>Short</i> one.")

        restored()

        self.viewing.refresh_from_db()
        self.assertEqual(self.viewing.review, "Short one.")

    def test_an_import_still_to_finish_is_read_as_plain_text(self):
        waiting = self.item("letterboxd", movie=self.movie, review="<b>Bold</b> &amp; more")
        ImportItem.objects.filter(pk=waiting.pk).update(state=ImportItem.MATCHED)

        restored()

        waiting.refresh_from_db()
        self.assertEqual(waiting.review, "Bold & more")

    def test_a_review_changed_since_the_import_is_left_as_it_is(self):
        Watched.objects.filter(pk=self.viewing.pk).update(review="Mine now.")

        self.assertIn("0 imported reviews", restored())

        self.viewing.refresh_from_db()
        self.assertEqual(self.viewing.review, "Mine now.")

    def test_a_dry_run_counts_and_writes_nothing_and_a_second_run_finds_nothing(self):
        self.item("letterboxd", movie=self.movie, review=LETTERBOXD)

        self.assertIn("1 imported reviews would be", restored("--dry-run"))
        self.viewing.refresh_from_db()
        self.assertEqual(self.viewing.review, LETTERBOXD[:500])

        restored()

        self.assertIn("0 imported reviews", restored())
