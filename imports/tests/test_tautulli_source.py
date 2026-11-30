"""Reading a Tautulli history: which plays count, whose they are, and what they amount to."""

import datetime
import io
import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from imports.models import ImportJob
from imports.services import UnreadableExport, start
from imports.sources import MOVIE, TV, WATCHED, Refused, source
from imports.sources.ledger import CROWDED_DAY

# 2024-03-02 21:00 UTC: an evening in Paris, the same day there.
EVENING = 1709413200


def play(**fields):
    row = {
        "row_id": 1,
        "date": EVENING,
        "user": "alex",
        "user_id": 7,
        "media_type": "movie",
        "title": "Heat",
        "year": 1995,
        "watched_status": 1,
        "guid": "plex://movie/5d776",
    }
    row.update(fields)
    return row


def history(*rows, shape="api"):
    table = {"draw": 1, "recordsTotal": len(rows), "data": list(rows)}
    if shape == "api":
        body = {"response": {"result": "success", "message": None, "data": table}}
    elif shape == "table":
        body = table
    else:
        body = list(rows)
    return io.BytesIO(json.dumps(body).encode())


def read(*rows, **kwargs):
    return source("tautulli").entries(history(*rows, **kwargs))


@override_settings(TIME_ZONE="Europe/Paris")
class TautulliSourceTests(SimpleTestCase):
    def test_every_shape_of_the_answer_is_read(self):
        for shape in ("api", "table", "rows"):
            with self.subTest(shape=shape):
                (entry,) = read(play(), shape=shape)
                self.assertEqual(entry.kind, MOVIE)
                self.assertEqual(entry.title, "Heat")

    def test_a_file_that_is_not_a_history_is_not_read_as_one(self):
        for body in (b"not json", b'{"Items": []}', b'[{"Name": "Heat"}]', b"{}"):
            with self.subTest(body=body):
                self.assertIsNone(source("tautulli").entries(io.BytesIO(body)))

    def test_an_answer_tautulli_marked_as_failed_is_not_a_history(self):
        body = {"response": {"result": "error", "message": "Invalid apikey", "data": {}}}
        self.assertIsNone(source("tautulli").entries(io.BytesIO(json.dumps(body).encode())))

    def test_only_a_play_tautulli_counts_as_watched_is_a_viewing(self):
        entries = read(
            play(row_id=1, watched_status=1),
            play(row_id=2, watched_status=0.5, title="Ronin", year=1998),
            play(row_id=3, watched_status=0, title="Thief", year=1981),
        )

        self.assertEqual([entry.title for entry in entries], ["Heat"])

    def test_each_play_of_a_film_is_a_viewing_under_its_own_row(self):
        (entry,) = read(play(row_id=4), play(row_id=9, date=EVENING + 86400 * 30))

        self.assertEqual(entry.shelf, WATCHED)
        self.assertEqual(
            entry.viewings,
            (("4", datetime.date(2024, 3, 2)), ("9", datetime.date(2024, 4, 1))),
        )
        self.assertTrue(entry.rewatch)

    def test_a_play_is_dated_in_this_servers_time(self):
        late = 1709418600  # 22:30 UTC, half past eleven in Paris
        after_midnight = 1709422200  # 23:30 UTC, half past midnight in Paris

        (entry,) = read(play(row_id=1, date=late), play(row_id=2, date=after_midnight))

        self.assertEqual(
            [day for _ref, day in entry.viewings],
            [datetime.date(2024, 3, 2), datetime.date(2024, 3, 3)],
        )

    def test_an_older_agent_names_the_film(self):
        (entry,) = read(play(guid="com.plexapp.agents.imdb://tt0113277?lang=en"))

        self.assertEqual(entry.ids, {"imdb": "tt0113277"})

    def test_a_film_without_a_number_is_one_film_across_rescans(self):
        # Tautulli's own key changes when Plex adds the file again.
        entries = read(play(row_id=1, rating_key=10), play(row_id=2, rating_key=99))

        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].ids, {})

    def test_episodes_fold_into_their_season_each_on_the_day_first_seen(self):
        def episode(row_id, number, day):
            return play(
                row_id=row_id,
                media_type="episode",
                title=f"Episode {number}",
                grandparent_title="The Wire",
                parent_media_index="1",
                media_index=str(number),
                year=2002,
                date=EVENING + 86400 * day,
                guid=f"com.plexapp.agents.thetvdb://79126/1/{number}?lang=en",
            )

        (season,) = read(episode(1, 1, 0), episode(2, 2, 1), episode(3, 1, 9))

        self.assertEqual(season.kind, TV)
        self.assertEqual(season.title, "The Wire")
        self.assertIsNone(season.year)
        self.assertEqual(season.ids, {"tvdb": "79126"})
        self.assertEqual(season.season_number, 1)
        self.assertEqual(
            season.episode_days,
            ((1, datetime.date(2024, 3, 2)), (2, datetime.date(2024, 3, 3))),
        )

    def test_an_episode_that_says_no_place_is_left_out(self):
        entries = read(
            play(media_type="episode", grandparent_title="The Wire", media_index="1"),
            play(media_type="track", title="A song"),
        )

        self.assertEqual(entries, [])

    def test_a_history_of_several_people_is_refused_with_what_to_change(self):
        with self.assertRaisesMessage(Refused, "&user="):
            read(play(user_id=7, user="alex"), play(row_id=2, user_id=8, user="sam"))

    def test_a_catch_up_day_arrives_undated(self):
        rows = [play(row_id=n, title=f"Film {n}", year=1990) for n in range(CROWDED_DAY + 1)]

        entries = read(*rows)

        self.assertTrue(all(entry.viewings[0][1] is None for entry in entries))
        # Still the day the history logged them.
        self.assertEqual({entry.recorded_on for entry in entries}, {datetime.date(2024, 3, 2)})


class TautulliUploadTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("member", password="secret")

    def setUp(self):
        self.client.force_login(self.user)

    def upload(self, source_key, size):
        rows = [play(row_id=1)]
        padding = size - len(json.dumps(rows))
        rows[0]["padding"] = "x" * max(padding, 0)
        body = io.BytesIO(json.dumps(rows).encode())
        body.name = "history.json"
        with patch("imports.views.tasks.queue_scan"):
            return self.client.post(reverse("import_start"), {"source": source_key, "export": body})

    def test_a_tautulli_history_may_be_larger_than_any_other_export(self):
        self.upload("tautulli", 9 * 1024 * 1024)

        self.assertTrue(ImportJob.objects.filter(source="tautulli").exists())

    def test_another_export_that_large_is_refused(self):
        self.upload("jellyfin", 9 * 1024 * 1024)

        self.assertFalse(ImportJob.objects.exists())

    def test_a_history_of_several_people_is_refused_before_anything_is_filed(self):
        with self.assertRaisesMessage(UnreadableExport, "&user="):
            start(self.user, "tautulli", history(play(user_id=7), play(row_id=2, user_id=8)))

        self.assertFalse(ImportJob.objects.exists())


class TautulliHostileTests(SimpleTestCase):
    def test_a_date_past_the_calendar_is_no_date_rather_than_a_crash(self):
        (entry,) = read(play(date=2**40))

        self.assertEqual(entry.viewings, (("1", None),))

    def test_two_series_of_one_name_stay_two(self):
        def episode(row_id, tvdb, show_key):
            return play(
                row_id=row_id,
                media_type="episode",
                grandparent_title="Shameless",
                grandparent_rating_key=show_key,
                parent_media_index=1,
                media_index=1,
                guid=f"com.plexapp.agents.thetvdb://{tvdb}/1/1?lang=en",
            )

        for rows in (
            (episode(1, "161511", 5), episode(2, "79434", 6)),
            (episode(1, "", 5), episode(2, "", 6)),
        ):
            with self.subTest(rows=rows):
                self.assertEqual(len(read(*rows)), 2)
