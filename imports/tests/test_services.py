"""Reading a file into a proposal, and writing an approved one: complete, never replace."""

import datetime
import gzip
import io
import json
import zipfile
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from fedi.models import FediActivity
from imports import decisions, services
from imports.matching import Match, Matcher
from imports.models import ImportItem, ImportJob
from imports.sources import MOVIE, TV, Entry, Extras, Refused, Source
from moviebuff.viewings import REVIEW_KEPT, Held
from moviebuff.year_review import films_seen
from movies.models import Movie, Watched, Watchlist
from tv.models import (
    TvEpisode,
    TvProgress,
    TvSeason,
    TvShow,
    TvWatch,
    TvWatchlist,
    TvWatchRemoval,
)
from tv.services.progress import set_progress
from tv.services.removals import unmark_watched

WATCHED_CSV = (
    "Date,Name,Year,Letterboxd URI,Rating,Rewatch,Tags,Watched Date\n"
    "2023-11-02,Parasite,2019,https://boxd.it/a,4,,,2019-12-01\n"
    "2023-11-03,Heat,1995,https://boxd.it/b,5,,,2011-02-02\n"
)
WATCHLIST_CSV = "Date,Name,Year,Letterboxd URI\n2023-11-02,GoodFellas,1990,https://boxd.it/c\n"
REWATCHED_CSV = (
    "Date,Name,Year,Letterboxd URI,Rating,Rewatch,Tags,Watched Date\n"
    "2019-12-02,Heat,1995,https://boxd.it/d,3,,,2019-12-01\n"
    "2026-03-15,Heat,1995,https://boxd.it/e,4.5,Yes,,2026-03-14\n"
)


def letterboxd_zip(**files):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        for name, body in files.items():
            zf.writestr(name, body)
    buffer.seek(0)
    return buffer


def mal_gz(*animes):
    body = f"<myanimelist>{''.join(animes)}</myanimelist>"
    return io.BytesIO(gzip.compress(body.encode()))


def anime(mal_id, **fields):
    fields.setdefault("series_title", f"Anime {mal_id}")
    fields.setdefault("series_type", "TV")
    cells = "".join(f"<{tag}>{value}</{tag}>" for tag, value in fields.items())
    return f"<anime><series_animedb_id>{mal_id}</series_animedb_id>{cells}</anime>"


class StartTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("member", password="x")

    def test_a_file_becomes_one_row_per_title(self):
        job = services.start(
            self.user,
            "letterboxd",
            letterboxd_zip(**{"diary.csv": WATCHED_CSV, "watchlist.csv": WATCHLIST_CSV}),
            filename="export.zip",
        )

        self.assertEqual(job.total, 3)
        self.assertEqual(job.items.count(), 3)
        self.assertEqual(job.filename, "export.zip")
        self.assertEqual(
            sorted(job.items.values_list("title", flat=True)),
            ["GoodFellas", "Heat", "Parasite"],
        )

    def test_two_titles_alike_past_what_a_row_holds_stay_two_rows(self):
        title = "A" * 300
        reader = Mock(link_hosts=())
        reader.entries.return_value = [
            Entry(source_ref=f"season:{title}|{number}", kind=TV, title=title, season_number=number)
            for number in (1, 2)
        ]
        reader.extras.return_value = Extras()

        with patch.object(services, "source", return_value=reader):
            job = services.start(self.user, "plex", io.BytesIO(b"{}"))

        self.assertEqual(job.items.count(), 2)

    def test_what_the_source_said_is_kept_on_the_row(self):
        job = services.start(self.user, "letterboxd", letterboxd_zip(**{"diary.csv": WATCHED_CSV}))
        item = job.items.get(title="Parasite")

        self.assertEqual(item.year, 2019)
        self.assertEqual(item.rating, 4.0)
        self.assertEqual(item.shelf, "watched")
        self.assertEqual(item.watched_date, datetime.date(2019, 12, 1))
        self.assertEqual(item.link, "https://boxd.it/a")
        self.assertEqual(item.state, ImportItem.UNMATCHED)
        self.assertFalse(item.selected)

    def test_a_link_is_kept_only_as_a_page_of_the_sources_site_the_row_holds_whole(self):
        links = [
            "https://example.org/a",
            "http://example.org/a",
            "javascript:alert(1)",
            "https://example.org/" + "a" * 240,
            "https://elsewhere.net/a",
            "https://someone@example.org/a",
            "https://example.org.elsewhere.net/a",
        ]
        entries = [
            Entry(source_ref=str(place), kind=MOVIE, title="Heat", link=link)
            for place, link in enumerate(links)
        ]
        reader = Source(
            key="letterboxd",
            label="L",
            hint="",
            accepts="",
            read=lambda _: entries,
            link_hosts=("example.org",),
        )

        with patch("imports.services.source", return_value=reader):
            job = services.start(self.user, "letterboxd", io.BytesIO(b""))

        kept = job.items.order_by("source_ref").values_list("link", flat=True)
        self.assertEqual(list(kept), ["https://example.org/a", "", "", "", "", "", ""])

    def test_the_wrong_file_is_said_rather_than_crashed_on(self):
        with self.assertRaises(services.UnreadableExport):
            services.start(self.user, "letterboxd", io.BytesIO(b"Name,Year\nHeat,1995"))

    def test_a_file_its_reader_refuses_is_said_in_the_readers_words(self):
        reader = Source(key="letterboxd", label="L", hint="", accepts="", read=Mock())
        reader.read.side_effect = Refused("Choose the other file.")

        with (
            patch("imports.services.source", return_value=reader),
            self.assertRaisesMessage(services.UnreadableExport, "Choose the other file."),
        ):
            services.start(self.user, "letterboxd", io.BytesIO(b""))

    def test_an_import_filed_beside_one_still_open_is_refused(self):
        # A media server's library is filed by a worker, after the page checked for an open import.
        ImportJob.objects.create(user=self.user, source="jellyfin", state=ImportJob.REVIEW)

        with self.assertRaisesMessage(services.UnreadableExport, "Finish or discard"):
            services.start(self.user, "letterboxd", letterboxd_zip(**{"diary.csv": WATCHED_CSV}))

        self.assertEqual(ImportJob.objects.count(), 1)

    def test_a_source_this_server_does_not_read_is_refused(self):
        with self.assertRaises(services.UnreadableExport):
            services.start(self.user, "simkl", letterboxd_zip(**{"diary.csv": WATCHED_CSV}))

    def test_numbers_no_column_holds_are_left_out_rather_than_crashed_on(self):
        jellyfin = {
            "Items": [
                {
                    "Id": "a1",
                    "Name": "Heat",
                    "Type": "Movie",
                    "ProductionYear": -4,
                    "UserData": {"Played": True},
                },
                {
                    "Id": "e1",
                    "Type": "Episode",
                    "SeriesId": "s1",
                    "SeriesName": "Severance",
                    "ParentIndexNumber": 99999999999,
                    "IndexNumber": 1,
                    "UserData": {"Played": True},
                },
            ]
        }
        for key, upload, title in (
            (
                "letterboxd",
                letterboxd_zip(
                    **{"watched.csv": "Date,Name,Year,Letterboxd URI\n2023-11-02,Heat,-1995,\n"}
                ),
                "Heat",
            ),
            (
                "mal",
                mal_gz(anime(1, my_watched_episodes=-3, series_episodes=-12, my_score=-4)),
                "Anime 1",
            ),
            ("jellyfin", io.BytesIO(json.dumps(jellyfin).encode()), "Heat"),
        ):
            with self.subTest(key):
                ImportJob.objects.filter(user=self.user).delete()
                item = services.start(self.user, key, upload).items.get(title=title)

                self.assertIsNone(item.year)
                self.assertIsNone(item.rating)
                self.assertEqual((item.episodes_watched, item.episodes_total), (0, 0))

        self.assertFalse(ImportItem.objects.exclude(season_number=None).exists())

    def test_episodes_numbered_past_what_a_column_holds_are_left_out(self):
        entry = Entry(
            source_ref="s",
            kind=TV,
            title="Severance",
            year=2**31,
            episodes_watched=2**40,
            episode_numbers=(1, -2, 2**31),
            episode_days=((1, None), (2**31, None)),
            rating=7.5,
            episode_ratings=((-1, 4.0), (1, 3.0), (2, -1.0), (3, 9.0)),
        )
        reader = Source(key="jellyfin", label="J", hint="", accepts="", read=lambda _: [entry])

        with patch("imports.services.source", return_value=reader):
            item = services.start(self.user, "jellyfin", io.BytesIO(b"")).items.get()

        self.assertIsNone(item.year)
        self.assertIsNone(item.rating)
        self.assertEqual(item.episodes_watched, 0)
        self.assertEqual(item.episode_numbers, [1])
        self.assertEqual(item.episode_days, {"1": None})
        self.assertEqual(item.episode_ratings, {"1": 3.0})

    def test_an_export_holding_nothing_is_said_rather_than_filed_empty(self):
        with self.assertRaises(services.UnreadableExport):
            services.start(
                self.user,
                "letterboxd",
                letterboxd_zip(**{"diary.csv": "Date,Name,Year,Letterboxd URI\n"}),
            )


class ScanTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("member", password="x")
        cls.job = services.start(
            cls.user, "letterboxd", letterboxd_zip(**{"diary.csv": WATCHED_CSV})
        )

    def test_a_certain_match_arrives_ticked(self):
        movie = Movie.objects.create(tmdb_id=496243, title="Parasite", overview="")
        matcher = Mock()
        matcher.match.side_effect = lambda entry: (
            Match(movie=movie, certain=True) if entry.title == "Parasite" else Match(note="x")
        )

        services.scan(self.job, matcher=matcher)

        item = self.job.items.get(title="Parasite")
        self.assertEqual(item.state, ImportItem.MATCHED)
        self.assertTrue(item.selected)
        self.assertEqual(item.movie, movie)

    def test_a_film_found_by_search_and_new_here_arrives_ticked(self):
        found = {
            "Parasite": {"id": 496243, "title": "Parasite", "release_date": "2019-05-30"},
            "Heat": {"id": 949, "title": "Heat", "release_date": "1995-12-15"},
        }
        connector = Mock()
        connector.search_movie.side_effect = lambda title, year=None, adult=False: [found[title]]

        services.scan(self.job, matcher=Matcher(connector=connector))

        item = self.job.items.get(title="Parasite")
        self.assertEqual(item.state, ImportItem.MATCHED)
        self.assertTrue(item.selected)

    def test_the_matcher_reads_the_row_as_the_file_gave_it(self):
        matcher = Mock()
        matcher.match.return_value = Match(note="x")

        services.scan(self.job, matcher=matcher)

        read = {call.args[0].title: call.args[0] for call in matcher.match.call_args_list}
        self.assertEqual(read["Parasite"].link, "https://boxd.it/a")
        self.assertEqual(read["Parasite"].year, 2019)

    def test_a_doubtful_match_arrives_unticked_with_its_reason(self):
        movie = Movie.objects.create(tmdb_id=1, title="Heat", overview="")
        matcher = Mock()
        matcher.match.side_effect = lambda entry: (
            Match(movie=movie, note="Two titles match.") if entry.title == "Heat" else Match()
        )

        services.scan(self.job, matcher=matcher)

        item = self.job.items.get(title="Heat")
        self.assertEqual(item.state, ImportItem.DOUBTFUL)
        self.assertFalse(item.selected)
        self.assertEqual(item.note, "Two titles match.")

    def test_two_titles_matched_to_one_movie_are_both_left_unticked_once(self):
        movie = Movie.objects.create(tmdb_id=948, title="Halloween", overview="")
        matcher = Mock()
        matcher.match.side_effect = lambda entry: (
            Match(movie=movie, certain=True)
            if entry.title == "Parasite"
            else Match(movie=movie, note="Several titles match.")
        )
        said = "Another title in this import was matched to this same movie."

        services.scan(self.job, matcher=matcher)
        services.scan(self.job, matcher=matcher)

        parasite, heat = self.job.items.get(title="Parasite"), self.job.items.get(title="Heat")
        for item in (parasite, heat):
            self.assertEqual(item.state, ImportItem.DOUBTFUL)
            self.assertFalse(item.selected)
        self.assertEqual(parasite.note, said)
        self.assertEqual(heat.note, f"{said} Several titles match.")

        # The member's own tick outlives the scan being run again, in another language.
        french = "Un autre titre de cet import correspond aussi à ce film."
        ImportItem.objects.filter(pk=parasite.pk).update(selected=True, note=french)
        services.scan(self.job, matcher=matcher)
        self.assertTrue(self.job.items.get(pk=parasite.pk).selected)

    def test_a_row_another_writer_took_meanwhile_is_not_written_again(self):
        job = ImportJob.objects.create(user=self.user, source="letterboxd", total=2)
        movie = Movie.objects.create(tmdb_id=949, title="Heat", overview="")
        first, second = (
            ImportItem.objects.create(
                job=job,
                source_ref=ref,
                kind="movie",
                title="Heat",
                movie=movie,
                shelf="watched",
                state=ImportItem.MATCHED,
                selected=True,
            )
            for ref in ("a", "b")
        )
        written = services._write

        def write_while_another_takes_the_second(user, item, source_key):
            ImportItem.objects.filter(pk=second.pk).update(state=ImportItem.APPLIED)
            return written(user, item, source_key)

        with patch.object(services, "_write", side_effect=write_while_another_takes_the_second):
            services.apply(job)

        second.refresh_from_db()
        self.assertEqual(second.state, ImportItem.APPLIED)
        self.assertEqual(second.outcome, "")

    def test_one_title_twice_or_a_series_twice_is_no_mistake(self):
        job = ImportJob.objects.create(user=self.user, source="jellyfin", total=4)
        for ref, title in (("a", "Heat"), ("b", "Heat"), ("c", "86"), ("d", "86 Part 2")):
            ImportItem.objects.create(job=job, source_ref=ref, kind="movie", title=title, year=1995)
        movie = Movie.objects.create(tmdb_id=949, title="Heat", overview="")
        show = TvShow.objects.create(tmdb_id=95479, title="86")
        matcher = Mock()
        matcher.match.side_effect = lambda entry: Match(
            movie=movie if entry.title == "Heat" else None,
            show=None if entry.title == "Heat" else show,
            certain=True,
        )

        services.scan(job, matcher=matcher)

        self.assertFalse(job.items.exclude(state=ImportItem.MATCHED).exists())

    def test_a_row_becomes_what_it_matched_rather_than_what_the_file_called_it(self):
        show = TvShow.objects.create(tmdb_id=87108, title="Chernobyl")
        matcher = Mock()
        matcher.match.return_value = Match(show=show, note="This is a series of that name.")

        services.scan(self.job, matcher=matcher)

        item = self.job.items.get(title="Parasite")
        self.assertEqual(item.kind, "tv")
        self.assertEqual(item.show, show)
        self.assertFalse(item.is_movie)

    def test_where_a_cour_starts_is_kept_on_the_row(self):
        show = TvShow.objects.create(tmdb_id=95479, title="86")
        season = TvSeason.objects.create(show=show, season_number=1)
        matcher = Mock()
        matcher.match.return_value = Match(
            show=show, season=season, certain=True, episode_offset=11
        )

        services.scan(self.job, matcher=matcher)

        self.assertEqual(self.job.items.first().episode_offset, 11)

    def test_nothing_found_is_left_for_the_member_to_search_for(self):
        matcher = Mock()
        matcher.match.return_value = Match(note="Nothing answers to this.")

        services.scan(self.job, matcher=matcher)

        item = self.job.items.get(title="Heat")
        self.assertEqual(item.state, ImportItem.UNMATCHED)
        self.assertIsNone(item.movie)

    def test_one_title_breaking_the_lookup_does_not_stop_the_list(self):
        movie = Movie.objects.create(tmdb_id=1, title="Heat", overview="")
        matcher = Mock()
        matcher.match.side_effect = [
            RuntimeError("the connector exploded"),
            Match(movie=movie, certain=True),
        ]

        services.scan(self.job, matcher=matcher)

        self.assertEqual(self.job.items.filter(state=ImportItem.UNMATCHED).count(), 1)
        self.assertEqual(self.job.items.filter(state=ImportItem.MATCHED).count(), 1)

    def test_the_job_ends_waiting_for_the_member(self):
        matcher = Mock()
        matcher.match.return_value = Match(note="x")

        services.scan(self.job, matcher=matcher)

        self.job.refresh_from_db()
        self.assertEqual(self.job.state, ImportJob.REVIEW)
        self.assertEqual(self.job.scanned, self.job.total)

    def test_a_second_scan_does_not_look_up_what_is_already_settled(self):
        movie = Movie.objects.create(tmdb_id=1, title="Heat", overview="")
        matcher = Mock()
        matcher.match.return_value = Match(movie=movie, certain=True)
        services.scan(self.job, matcher=matcher)
        matcher.match.reset_mock()

        services.scan(self.job, matcher=matcher)

        matcher.match.assert_not_called()

    def test_a_batch_settles_only_its_own_and_says_what_is_left(self):
        movie = Movie.objects.create(tmdb_id=1, title="Heat", overview="")
        matcher = Mock()
        matcher.match.return_value = Match(movie=movie, certain=True)

        left = services.scan(self.job, matcher=matcher, limit=1)

        self.assertEqual(left, 1)
        self.assertTrue(self.job.items.get(state=ImportItem.MATCHED).selected)
        self.assertEqual(matcher.match.call_count, 1)
        self.job.refresh_from_db()
        self.assertEqual(self.job.state, ImportJob.SCANNING)
        self.assertEqual(self.job.scanned, 1)

    def test_carrying_on_finishes_the_job(self):
        movie = Movie.objects.create(tmdb_id=1, title="Heat", overview="")
        matcher = Mock()
        matcher.match.return_value = Match(movie=movie, certain=True)
        services.scan(self.job, matcher=matcher, limit=1)

        left = services.scan(self.job, matcher=matcher, limit=1)

        self.assertEqual(left, 0)
        self.job.refresh_from_db()
        self.assertEqual(self.job.state, ImportJob.REVIEW)
        self.assertEqual(self.job.scanned, self.job.total)

    def test_a_title_nothing_answers_to_is_not_looked_up_for_ever(self):
        matcher = Mock()
        matcher.match.return_value = Match()

        services.scan(self.job, matcher=matcher)
        matcher.match.reset_mock()
        services.scan(self.job, matcher=matcher)

        matcher.match.assert_not_called()


class LastDecisionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("member", password="x")
        Movie.objects.create(tmdb_id=496243, title="Parasite", overview="")
        cls.heat = Movie.objects.create(tmdb_id=949, title="Heat", overview="")
        # What the member chose last time over what the lookup finds.
        cls.other = Movie.objects.create(tmdb_id=7, title="Parasite (1982)", overview="")

    def earlier(self, **rows):
        job = ImportJob.objects.create(user=self.user, source="letterboxd", state=ImportJob.DONE)
        for ref, fields in rows.items():
            ImportItem.objects.create(job=job, source_ref=ref, kind="movie", title=ref, **fields)

    def scan(self):
        job = services.start(self.user, "letterboxd", letterboxd_zip(**{"diary.csv": WATCHED_CSV}))
        matcher = Mock()
        matcher.match.side_effect = lambda entry: Match(
            movie=Movie.objects.get(title=entry.title), certain=True
        )
        services.scan(job, matcher=matcher)
        return {item.title: item for item in job.items.all()}, matcher

    def test_a_pick_comes_back_ticked_and_a_title_left_out_is_asked_again(self):
        self.earlier(
            **{
                "parasite::2019": {
                    "movie": self.other,
                    "picked": True,
                    "selected": True,
                    "state": ImportItem.APPLIED,
                },
                "heat::1995": {"movie": self.heat, "state": ImportItem.LEFT_OUT},
            }
        )

        rows, matcher = self.scan()

        parasite, heat = rows["Parasite"], rows["Heat"]
        self.assertEqual((parasite.movie, parasite.state), (self.other, ImportItem.MATCHED))
        self.assertTrue(parasite.selected and parasite.picked)
        self.assertEqual(parasite.note, "You picked this one in your last import.")
        self.assertEqual([call.args[0].title for call in matcher.match.call_args_list], ["Heat"])
        self.assertEqual((heat.state, heat.selected), (ImportItem.DOUBTFUL, False))
        self.assertEqual(heat.note, "You left this one out in your last import.")

    def test_a_pick_the_member_then_unticked_is_not_carried(self):
        self.earlier(
            **{"parasite::2019": {"movie": self.other, "picked": True, "state": "matched"}}
        )

        rows, _matcher = self.scan()

        self.assertEqual(rows["Parasite"].note, "")

    def test_a_pick_whose_title_is_gone_is_looked_up_again_without_a_word(self):
        gone = Movie.objects.create(tmdb_id=8, title="Gone", overview="")
        self.earlier(**{"parasite::2019": {"movie": gone, "picked": True, "selected": True}})
        gone.delete()

        rows, _matcher = self.scan()

        self.assertEqual((rows["Parasite"].state, rows["Parasite"].note), (ImportItem.MATCHED, ""))

    def test_only_the_last_import_that_looked_a_title_up_speaks_for_it(self):
        left_out = {"movie": self.heat, "state": ImportItem.LEFT_OUT}
        self.earlier(**{"heat::1995": left_out, "parasite::2019": left_out})
        self.earlier(**{"heat::1995": {"movie": self.heat, "state": ImportItem.APPLIED}})
        # One that asked again and was finished without an answer, one that stopped before it.
        asked = {"movie": self.other, "state": ImportItem.DOUBTFUL, "note": "Left out last time."}
        self.earlier(**{"parasite::2019": asked})
        self.earlier(**{"parasite::2019": {"state": ImportItem.UNMATCHED}})

        rows, _matcher = self.scan()

        self.assertEqual((rows["Heat"].state, rows["Heat"].note), (ImportItem.MATCHED, ""))
        self.assertEqual(rows["Parasite"].note, "You left this one out in your last import.")


class RecheckTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("member", password="x")
        cls.film = Movie.objects.create(tmdb_id=949, title="Heat", overview="")
        cls.show = TvShow.objects.create(tmdb_id=1, title="Heat")

    def job(self, source, **rows):
        job = ImportJob.objects.create(
            user=self.user,
            source=source,
            state=ImportJob.REVIEW,
            total=len(rows),
            scanned=len(rows),
        )
        for ref, fields in rows.items():
            fields = {"state": ImportItem.DOUBTFUL, "kind": TV, "show": self.show, **fields}
            ImportItem.objects.create(job=job, source_ref=ref, title="Heat", year=1995, **fields)
        return job

    def test_a_recheck_ticks_what_the_lookup_finds_now_and_spares_the_members_choices(self):
        doubtful = {"note": "Your export named this a movie, and this is a series of that name."}
        job = self.job(
            "letterboxd",
            asked=doubtful,
            ticked={**doubtful, "selected": True},
            picked={**doubtful, "picked": True},
        )
        other = self.job("trakt", asked=doubtful)
        matcher = Mock()
        matcher.match.side_effect = lambda entry: Match(movie=self.film, certain=entry.is_movie)

        with patch("imports.services.Matcher", return_value=matcher):
            call_command("recheck_open_imports", stdout=io.StringIO())

        rows = {item.source_ref: item for item in job.items.all()}
        asked = rows["asked"]
        self.assertEqual(
            (asked.state, asked.kind, asked.movie, asked.show), ("matched", MOVIE, self.film, None)
        )
        self.assertTrue(asked.selected)
        for ref in ("ticked", "picked"):
            self.assertEqual((rows[ref].state, rows[ref].show), (ImportItem.DOUBTFUL, self.show))
        job.refresh_from_db()
        self.assertEqual((job.state, job.scanned), (ImportJob.REVIEW, 3))
        self.assertEqual(other.items.get().state, ImportItem.DOUBTFUL)


class OpenImportTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("member", password="x")
        cls.heat = Movie.objects.create(tmdb_id=949, title="Heat", overview="")
        cls.thief = Movie.objects.create(tmdb_id=11524, title="Thief", overview="")

    def test_each_part_writes_what_is_newly_ticked_and_the_last_one_ends_the_import(self):
        job = ImportJob.objects.create(user=self.user, source="letterboxd", state=ImportJob.REVIEW)
        heat = ImportItem.objects.create(
            job=job,
            source_ref="a",
            kind="movie",
            title="Heat",
            movie=self.heat,
            shelf="watched",
            state=ImportItem.MATCHED,
            selected=True,
        )
        thief = ImportItem.objects.create(
            job=job,
            source_ref="b",
            kind="movie",
            title="Thief",
            movie=self.thief,
            shelf="watched",
            state=ImportItem.DOUBTFUL,
        )

        services.apply(job)

        job.refresh_from_db()
        thief.refresh_from_db()
        self.assertEqual(job.state, ImportJob.REVIEW)
        self.assertEqual(thief.state, ImportItem.DOUBTFUL)
        Watched.objects.filter(movie=self.heat).delete()
        ImportItem.objects.filter(pk=thief.pk).update(selected=True)

        decisions.start_writing(job)
        job.refresh_from_db()
        # A part being written takes no decision.
        self.assertEqual(decisions.leave_out(thief), (False, False))
        # The part being written, not everything written before it.
        self.assertEqual(services.progress(job), {"done": 0, "total": 1})
        services.apply(job)

        job.refresh_from_db()
        self.assertEqual(job.state, ImportJob.DONE)
        # Written once: what an earlier part wrote is not written again.
        self.assertFalse(Watched.objects.filter(movie=self.heat).exists())
        self.assertTrue(Watched.objects.filter(movie=self.thief).exists())
        heat.refresh_from_db()
        self.assertEqual(heat.state, ImportItem.APPLIED)


class MovieWriteTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("member", password="x")
        cls.movie = Movie.objects.create(
            tmdb_id=496243, title="Parasite", overview="", tmdb_poster_path=""
        )
        cls.job = ImportJob.objects.create(user=cls.user, source="letterboxd", total=1)

    def item(self, **fields):
        fields.setdefault("shelf", "watched")
        fields.setdefault("movie", self.movie)
        return ImportItem.objects.create(
            job=self.job,
            source_ref=fields.pop("source_ref", "parasite::2019"),
            kind="movie",
            title="Parasite",
            state=ImportItem.MATCHED,
            selected=True,
            **fields,
        )

    def test_a_film_the_member_never_logged_is_logged(self):
        self.item(rating=4.0, review="Sharp.", watched_date=datetime.date(2019, 12, 1))

        services.apply(self.job)

        entry = Watched.objects.get(user=self.user, movie=self.movie)
        self.assertEqual(entry.rating, 4.0)
        self.assertEqual(entry.review, "Sharp.")
        # Stored as local midnight, as the log form stores a day without a time: read back in
        # local time.
        self.assertEqual(timezone.localtime(entry.watched_date).date(), datetime.date(2019, 12, 1))
        self.assertEqual(entry.source, "letterboxd")
        self.assertEqual(entry.source_ref, "parasite::2019")

    def test_a_film_nothing_read_whole_is_read_before_it_is_written(self):
        read = Movie.objects.create(
            tmdb_id=27205, title="Inception", overview="", tmdb_poster_path="", last_updated=1
        )
        self.item(watched_date=datetime.date(2019, 12, 1))
        self.item(movie=read, source_ref="inception::2010")
        connector = Mock()
        connector.get_movie_details.return_value = {
            "runtime": 132,
            "genres": [{"id": 53, "name": "Thriller"}],
            "production_countries": [{"iso_3166_1": "KR", "name": "South Korea"}],
            "keywords": {"keywords": [{"id": 1, "name": "class differences"}]},
        }

        with patch.object(services, "TMDbConnector", return_value=connector):
            services.apply(self.job)

        self.movie.refresh_from_db()
        self.assertEqual((self.movie.runtime, self.movie.genres), ("132", ["Thriller"]))
        self.assertEqual(self.movie.sensitive_categories, [])
        asked = [call.args[0] for call in connector.get_movie_details.call_args_list]
        self.assertEqual(asked, [496243])
        self.assertEqual(Watched.objects.filter(user=self.user).count(), 2)

    def test_a_film_read_whole_as_a_hidden_kind_is_left_unplaced_and_a_failed_read_is_written(self):
        broken = Movie.objects.create(tmdb_id=1, title="Broken", overview="", tmdb_poster_path="")
        hidden = self.item(watched_date=datetime.date(2019, 12, 1))
        self.item(movie=broken, source_ref="broken::2000")
        connector = Mock()
        connector.get_movie_details.side_effect = [
            {"keywords": {"keywords": [{"id": 2, "name": "hentai"}]}},
            RuntimeError("not the network"),
        ]

        with (
            patch.object(services, "TMDbConnector", return_value=connector),
            self.assertLogs("movies.services", "ERROR"),
        ):
            services.apply(self.job)

        hidden.refresh_from_db()
        self.assertEqual(
            (hidden.state, hidden.movie, hidden.selected), (ImportItem.UNMATCHED, None, False)
        )
        written = Watched.objects.filter(user=self.user).values_list("movie", flat=True)
        self.assertEqual(list(written), [broken.pk])

    def test_a_film_seen_today_keeps_the_time_it_was_imported(self):
        self.item(watched_date=timezone.localdate())
        before = timezone.now()

        services.apply(self.job)

        entry = Watched.objects.get(user=self.user, movie=self.movie)
        self.assertGreaterEqual(entry.watched_date, before)

    def test_a_rating_the_member_already_gave_is_not_overwritten(self):
        Watched.objects.create(
            user=self.user, movie=self.movie, watched_date=timezone.now(), rating=2.0
        )
        self.item(rating=4.0)

        services.apply(self.job)

        entry = Watched.objects.get(user=self.user, movie=self.movie)
        self.assertEqual(entry.rating, 2.0)

    def test_a_review_arrives_whole_up_to_what_an_import_keeps(self):
        for written, kept, already_logged in (
            ("w" * 7000, "w" * 7000, False),
            ("w" * 7000, "w" * 7000, True),
            ("w" * (REVIEW_KEPT + 1), "w" * REVIEW_KEPT, False),
            ("One.\r\nTwo.", "One.\nTwo.", False),
        ):
            with self.subTest(length=len(written), already_logged=already_logged):
                Watched.all_viewings.filter(user=self.user).delete()
                self.job.items.all().delete()
                if already_logged:
                    Watched.objects.create(
                        user=self.user, movie=self.movie, watched_date=timezone.now()
                    )
                self.item(review=written)

                services.apply(self.job)

                self.assertEqual(Watched.objects.get(user=self.user).review, kept)

    def test_a_review_the_member_already_wrote_is_not_overwritten(self):
        Watched.objects.create(
            user=self.user,
            movie=self.movie,
            watched_date=timezone.now(),
            review="Mine.",
        )
        self.item(review="Theirs.")

        services.apply(self.job)

        self.assertEqual(Watched.objects.get(user=self.user).review, "Mine.")

    def test_a_film_logged_by_an_import_keeps_its_spoiler_warning_and_language(self):
        self.item(review="Tyler is him.", spoiler=True, language="en")

        services.apply(self.job)

        entry = Watched.objects.get(user=self.user, movie=self.movie)
        self.assertEqual((entry.spoiler, entry.language), (True, "en"))

    def test_a_spoiler_warning_or_a_language_over_no_words_is_not_kept(self):
        self.item(rating=4.0, spoiler=True, language="en")

        services.apply(self.job)

        entry = Watched.objects.get(user=self.user, movie=self.movie)
        self.assertEqual((entry.spoiler, entry.language), (False, ""))

    def test_a_review_filling_a_viewing_already_there_keeps_its_spoiler_warning(self):
        Watched.objects.create(
            user=self.user, movie=self.movie, watched_date=timezone.now(), rating=2.0
        )
        self.item(review="Tyler is him.", spoiler=True, language="en")

        services.apply(self.job)

        entry = Watched.objects.get(user=self.user, movie=self.movie)
        self.assertEqual(
            (entry.review, entry.spoiler, entry.language), ("Tyler is him.", True, "en")
        )

    def test_the_spoiler_box_the_member_set_on_their_own_review_stands(self):
        for theirs in (True, False):
            with self.subTest(member_ticked_it=theirs):
                Watched.objects.all().delete()
                Watched.objects.create(
                    user=self.user,
                    movie=self.movie,
                    watched_date=timezone.now(),
                    review="Mine.",
                    spoiler=theirs,
                )
                self.item(review="Theirs.", spoiler=not theirs, source_ref=f"ref-{theirs}")

                services.apply(self.job)

                self.assertIs(Watched.objects.get(user=self.user).spoiler, theirs)

    def test_a_rating_the_member_never_gave_is_added_to_what_they_had(self):
        Watched.objects.create(
            user=self.user, movie=self.movie, watched_date=timezone.now(), review="Mine."
        )
        self.item(rating=4.0, review="Theirs.")

        services.apply(self.job)

        entry = Watched.objects.get(user=self.user, movie=self.movie)
        self.assertEqual(entry.rating, 4.0)
        self.assertEqual(entry.review, "Mine.")
        self.assertEqual(Watched.objects.filter(user=self.user).count(), 1)

    def test_the_date_the_member_recorded_stands(self):
        theirs = timezone.now() - datetime.timedelta(days=400)
        Watched.objects.create(user=self.user, movie=self.movie, watched_date=theirs)
        self.item(rating=4.0, watched_date=datetime.date(2019, 12, 1))

        services.apply(self.job)

        entry = Watched.objects.get(user=self.user, movie=self.movie)
        self.assertEqual(entry.watched_date, theirs)

    def test_a_film_with_nothing_to_add_is_reported_as_such(self):
        Watched.objects.create(
            user=self.user,
            movie=self.movie,
            watched_date=timezone.now(),
            rating=2.0,
            review="Mine.",
        )
        item = self.item(rating=4.0, review="Theirs.")

        services.apply(self.job)

        item.refresh_from_db()
        self.assertEqual(item.state, ImportItem.UNCHANGED)

    def test_a_source_that_gave_no_date_leaves_the_viewing_dated_now(self):
        self.item(watched_date=None)

        services.apply(self.job)

        entry = Watched.objects.get(user=self.user, movie=self.movie)
        self.assertEqual(timezone.localtime(entry.watched_date).date(), timezone.localdate())

    def test_each_record_stands_where_its_source_dates_it(self):
        heat = Movie.objects.create(tmdb_id=949, title="Heat", overview="")
        ran = Movie.objects.create(tmdb_id=11645, title="Ran", overview="")
        self.item(watched_date=datetime.date(2019, 12, 1), recorded_on=datetime.date(2023, 1, 1))
        self.item(source_ref="heat::1995", movie=heat, recorded_on=datetime.date(2021, 5, 5))
        self.item(
            source_ref="ran::1985",
            movie=ran,
            shelf="watchlist",
            recorded_on=datetime.date(2022, 2, 2),
        )

        services.apply(self.job)

        stands = {
            title: timezone.localdate(act.stands_at)
            for title, act in (
                ("Parasite", Watched.objects.get(movie=self.movie).activity),
                ("Heat", Watched.objects.get(movie=heat).activity),
                ("Ran", FediActivity.objects.get(action="watchlist")),
            )
        }
        self.assertEqual(
            stands,
            {
                "Parasite": datetime.date(2019, 12, 1),
                "Heat": datetime.date(2021, 5, 5),
                "Ran": datetime.date(2022, 2, 2),
            },
        )

    def test_a_film_only_on_the_watchlist_goes_on_the_watchlist(self):
        self.item(shelf="watchlist")

        services.apply(self.job)

        self.assertTrue(Watchlist.objects.filter(user=self.user, movie=self.movie).exists())
        self.assertFalse(Watched.objects.filter(user=self.user).exists())

    def test_what_it_writes_is_for_whoever_the_member_s_default_is_for(self):
        profile = self.user.userprofile
        profile.default_visibility = "followers"
        profile.save()
        self.item()
        self.item(
            shelf="watchlist",
            movie=Movie.objects.create(tmdb_id=769, title="GoodFellas"),
            source_ref="goodfellas::1990",
        )

        services.apply(self.job)

        self.assertEqual(Watched.objects.get(user=self.user).visibility, "followers")
        self.assertEqual(Watchlist.objects.get(user=self.user).visibility, "followers")

    def test_an_unticked_row_writes_nothing(self):
        item = self.item(rating=4.0)
        ImportItem.objects.filter(pk=item.pk).update(selected=False)

        services.apply(self.job)

        self.assertFalse(Watched.objects.filter(user=self.user).exists())

    def test_reading_the_same_export_twice_does_not_double_the_diary(self):
        self.item(rating=4.0, watched_date=datetime.date(2019, 12, 1))
        services.apply(self.job)

        second = ImportJob.objects.create(user=self.user, source="letterboxd", total=1)
        ImportItem.objects.create(
            job=second,
            source_ref="parasite::2019",
            kind="movie",
            title="Parasite",
            movie=self.movie,
            shelf="watched",
            rating=4.0,
            state=ImportItem.MATCHED,
            selected=True,
        )
        services.apply(second)

        self.assertEqual(Watched.objects.filter(user=self.user).count(), 1)


class SeriesWriteTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("member", password="x")
        cls.show = TvShow.objects.create(tmdb_id=95479, title="Jujutsu Kaisen")
        cls.season = TvSeason.objects.create(show=cls.show, season_number=1, episode_count=24)
        for number in range(1, 25):
            TvEpisode.objects.create(season=cls.season, episode_number=number, name=f"E{number}")
        cls.job = ImportJob.objects.create(user=cls.user, source="mal", total=1)

    def item(self, **fields):
        fields.setdefault("shelf", "watched")
        fields.setdefault("show", self.show)
        fields.setdefault("season", self.season)
        return ImportItem.objects.create(
            job=self.job,
            source_ref=fields.pop("source_ref", "40748"),
            kind="tv",
            title="Jujutsu Kaisen",
            state=ImportItem.MATCHED,
            selected=True,
            **fields,
        )

    def test_an_episode_or_a_whole_season_put_onto_a_whole_series_says_nothing_was_written(self):
        rows = {
            "episode": {
                "shelf": "",
                "episodes_watched": 1,
                "episode_numbers": [0],
                "episode_ratings": {"0": 4.0},
                "lone_episode": True,
            },
            "season": {"shelf": "watched", "whole": True},
        }
        for name, fields in rows.items():
            with self.subTest(name):
                item = self.item(source_ref=f"{name}:tt2301451", season=None, **fields)

                services.apply(self.job)

                item.refresh_from_db()
                self.assertEqual(item.state, ImportItem.UNCHANGED)
                self.assertNotIn("Already on your account", item.outcome)
                self.assertFalse(TvWatch.objects.filter(user=self.user).exists())
                self.assertFalse(TvProgress.objects.filter(user=self.user).exists())

    def test_a_series_already_watched_through_is_not_lowered_to_watching(self):
        self.item(source_ref="all", episodes_watched=24, episodes_total=24)
        services.apply(self.job)
        before = TvProgress.objects.get(user=self.user, show=self.show)
        self.item(source_ref="checked-in", season=None, shelf="watching")

        services.apply(self.job)

        after = TvProgress.objects.get(user=self.user, show=self.show)
        self.assertEqual((before.state, after.state), (TvProgress.WATCHED, TvProgress.WATCHED))

    def test_a_season_watched_through_ticks_every_episode(self):
        self.item(rating=4.5, episodes_watched=24, episodes_total=24)

        services.apply(self.job)

        self.assertEqual(TvWatch.objects.filter(user=self.user, episode__isnull=False).count(), 24)
        watch = TvWatch.objects.get(user=self.user, season=self.season)
        self.assertEqual(watch.rating, 4.5)
        # Progress is the derived axis every shelf reads; the season viewing is what federates
        # "watched".
        self.assertEqual(
            TvProgress.objects.get(user=self.user, season=self.season).state,
            TvProgress.WATCHED,
        )

    def test_a_season_stopped_part_way_ticks_only_what_was_seen(self):
        self.item(episodes_watched=11, episodes_total=24)

        services.apply(self.job)

        watched = TvWatch.objects.filter(user=self.user, episode__isnull=False)
        self.assertEqual(watched.count(), 11)
        self.assertEqual(sorted(w.episode.episode_number for w in watched), list(range(1, 12)))

    def test_a_row_naming_its_episodes_ticks_those_and_not_the_first_so_many(self):
        # Named episodes are the three actually watched; a count would read as the first three.
        self.item(episodes_watched=3, episodes_total=3, episode_numbers=[14, 15, 16])

        services.apply(self.job)

        ticked = TvWatch.objects.filter(user=self.user, episode__isnull=False)
        self.assertEqual(
            sorted(ticked.values_list("episode__episode_number", flat=True)), [14, 15, 16]
        )

    def test_two_cours_of_one_season_tick_their_own_episodes(self):
        # A list numbers each cour from one, TMDB straight through: without the offset both tick
        # the first episodes.
        self.item(source_ref="41457", episodes_watched=11, episodes_total=11)
        self.item(source_ref="48569", episodes_watched=12, episodes_total=12, episode_offset=11)

        services.apply(self.job)

        ticked = TvWatch.objects.filter(user=self.user, episode__isnull=False)
        self.assertEqual(
            sorted(ticked.values_list("episode__episode_number", flat=True)),
            list(range(1, 24)),
        )

    def test_a_row_naming_its_episodes_counts_them_from_where_it_starts(self):
        self.item(episodes_watched=2, episodes_total=12, episode_offset=11, episode_numbers=[3, 4])

        services.apply(self.job)

        ticked = TvWatch.objects.filter(user=self.user, episode__isnull=False)
        self.assertEqual(sorted(ticked.values_list("episode__episode_number", flat=True)), [14, 15])

    def test_a_row_watched_through_short_of_its_season_stays_ticks(self):
        item = self.item(episodes_watched=12, episodes_total=12, episode_offset=12)

        services.apply(self.job)

        self.assertFalse(TvWatch.objects.filter(user=self.user, season=self.season).exists())
        self.assertEqual(
            TvProgress.objects.get(user=self.user, season=self.season).state,
            TvProgress.WATCHING,
        )
        item.refresh_from_db()
        self.assertEqual(item.state, ImportItem.APPLIED)

    def test_a_cours_offset_is_a_position_not_an_episode_number(self):
        # TMDB numbers One Piece's season 22 from episode 1089; the table's offset still means
        # twelve into it.
        season = TvSeason.objects.create(show=self.show, season_number=22, episode_count=30)
        for number in range(1089, 1119):
            TvEpisode.objects.create(season=season, episode_number=number)
        self.item(season=season, episodes_watched=12, episodes_total=12, episode_offset=12)

        services.apply(self.job)

        ticked = TvWatch.objects.filter(user=self.user, episode__isnull=False)
        self.assertEqual(
            sorted(ticked.values_list("episode__episode_number", flat=True)),
            list(range(1101, 1113)),
        )

    def test_an_episode_numbered_zero_left_unseen_keeps_a_season_unfinished(self):
        season = TvSeason.objects.create(show=self.show, season_number=2, episode_count=3)
        for number in range(3):
            TvEpisode.objects.create(season=season, episode_number=number)
        self.item(season=season, episodes_watched=2, episodes_total=2, episode_numbers=[1, 2])

        services.apply(self.job)

        self.assertFalse(TvWatch.objects.filter(user=self.user, season=season).exists())
        ticked = TvWatch.objects.filter(user=self.user, episode__season=season)
        self.assertEqual(sorted(ticked.values_list("episode__episode_number", flat=True)), [1, 2])

    def test_a_season_nothing_of_which_has_aired_gets_no_viewing(self):
        future = timezone.localdate() + datetime.timedelta(days=30)
        self.season.episodes.update(air_date=future)
        self.item(episodes_watched=24, episodes_total=24)

        services.apply(self.job)

        self.assertFalse(TvWatch.objects.filter(user=self.user, season=self.season).exists())

    def test_an_episode_named_ahead_of_its_airing_is_logged_as_by_hand(self):
        soon = timezone.localdate() + datetime.timedelta(days=10)
        self.season.episodes.filter(episode_number=5).update(air_date=soon)
        self.item(episodes_watched=1, episodes_total=1, episode_numbers=[5])

        services.apply(self.job)

        ticked = TvWatch.objects.filter(user=self.user, episode__season=self.season)
        self.assertEqual(list(ticked.values_list("episode__episode_number", flat=True)), [5])

    def test_a_row_naming_nothing_this_season_holds_declares_nothing(self):
        item = self.item(episodes_watched=2, episodes_total=2, episode_numbers=[90, 91])

        services.apply(self.job)

        self.assertFalse(TvWatch.objects.filter(user=self.user).exists())
        self.assertFalse(TvProgress.objects.filter(user=self.user).exists())
        item.refresh_from_db()
        self.assertEqual(item.state, ImportItem.UNCHANGED)

    def test_an_offset_past_the_end_of_the_season_declares_nothing(self):
        self.item(episodes_watched=12, episodes_total=12, episode_offset=24)

        services.apply(self.job)

        self.assertFalse(TvWatch.objects.filter(user=self.user).exists())
        self.assertFalse(TvProgress.objects.filter(user=self.user).exists())

    def test_one_episode_is_spoken_of_as_one(self):
        item = self.item(episodes_watched=1, episodes_total=1, episode_numbers=[5])

        services.apply(self.job)

        item.refresh_from_db()
        self.assertEqual(item.outcome, "Ticked off 1 episode.")

    def test_a_shelf_row_with_nothing_new_to_tick_does_not_say_it_ticked(self):
        first = self.item(source_ref="a", shelf="watching", episodes_watched=3)
        second = self.item(source_ref="b", shelf="watching", episodes_watched=3)

        services.apply(self.job)

        first.refresh_from_db()
        second.refresh_from_db()
        self.assertIn("Ticked off 3 episodes.", first.outcome)
        self.assertNotIn("Ticked off", second.outcome)

    def test_a_rated_row_finishing_the_season_speaks_for_all_of_it(self):
        self.item(source_ref="a", episodes_watched=12, episodes_total=12)
        self.item(
            source_ref="b", episodes_watched=12, episodes_total=12, episode_offset=12, rating=4.0
        )

        services.apply(self.job)

        viewing = TvWatch.objects.get(user=self.user, season=self.season)
        self.assertEqual(TvWatch.objects.filter(user=self.user, swept_by=viewing).count(), 24)

    def test_a_row_with_all_that_has_aired_is_no_viewing_of_a_season_still_coming_out(self):
        future = timezone.localdate() + datetime.timedelta(days=30)
        self.season.episodes.filter(episode_number__gt=12).update(air_date=future)
        self.item(episodes_watched=12, episodes_total=12)

        services.apply(self.job)

        self.assertFalse(TvWatch.objects.filter(user=self.user, season=self.season).exists())
        self.assertEqual(TvWatch.objects.filter(user=self.user, episode__isnull=False).count(), 12)
        self.assertEqual(
            TvProgress.objects.get(user=self.user, season=self.season).state,
            TvProgress.WATCHING,
        )

    def test_a_season_read_short_of_what_tmdb_counts_is_not_finished(self):
        self.season.episode_count = 60
        self.season.save(update_fields=["episode_count"])
        self.item(episodes_watched=24, episodes_total=24)

        services.apply(self.job)

        self.assertFalse(TvWatch.objects.filter(user=self.user, season=self.season).exists())

    def test_a_watching_typed_on_the_series_turns_watched_once_a_row_finishes_it(self):
        typed = TvProgress.objects.create(user=self.user, show=self.show, state=TvProgress.WATCHING)
        self.item(episodes_watched=24, episodes_total=24)

        services.apply(self.job)

        typed.refresh_from_db()
        self.assertEqual(typed.state, TvProgress.WATCHED)

    def test_a_watching_typed_on_the_season_turns_watched_once_the_stretches_finish_it(self):
        typed = TvProgress.objects.create(
            user=self.user, season=self.season, state=TvProgress.WATCHING
        )
        self.item(source_ref="a", episodes_watched=12, episodes_total=12)
        self.item(source_ref="b", episodes_watched=12, episodes_total=12, episode_offset=12)

        services.apply(self.job)

        typed.refresh_from_db()
        self.assertEqual(typed.state, TvProgress.WATCHED)

    def test_a_dropped_series_is_picked_up_again_by_an_episode_seen_after(self):
        dropped = TvProgress.objects.create(
            user=self.user, show=self.show, state=TvProgress.DROPPED
        )
        TvProgress.objects.filter(pk=dropped.pk).update(
            updated_at=timezone.now() - datetime.timedelta(days=10)
        )
        self.item(
            shelf="",
            episodes_watched=1,
            episode_numbers=[3],
            watched_date=timezone.localdate() - datetime.timedelta(days=1),
        )

        services.apply(self.job)

        self.assertFalse(
            TvProgress.objects.live().filter(user=self.user, state=TvProgress.DROPPED).exists()
        )

    def test_a_series_dropped_this_morning_stays_dropped_for_an_episode_seen_today(self):
        dropped = TvProgress.objects.create(
            user=self.user, show=self.show, state=TvProgress.DROPPED
        )
        today = timezone.localdate()
        self.item(shelf="", episodes_watched=1, episode_numbers=[3], watched_date=today)

        services.apply(self.job)

        dropped.refresh_from_db()
        self.assertIsNone(dropped.removed_at)

    def test_a_dropped_series_stays_dropped_for_an_episode_seen_before(self):
        dropped = TvProgress.objects.create(
            user=self.user, show=self.show, state=TvProgress.DROPPED
        )
        self.item(
            shelf="",
            episodes_watched=1,
            episode_numbers=[3],
            watched_date=timezone.localdate() - datetime.timedelta(days=30),
        )

        services.apply(self.job)

        dropped.refresh_from_db()
        self.assertIsNone(dropped.removed_at)

    def test_a_season_viewing_moves_to_the_day_an_import_finishes_it(self):
        started = timezone.now() - datetime.timedelta(days=40)
        viewing = TvWatch.objects.create(user=self.user, season=self.season, watched_date=started)
        for episode in TvEpisode.objects.filter(season=self.season, episode_number__lt=24):
            TvWatch.objects.create(user=self.user, episode=episode, watched_date=started)
        finished = timezone.localdate() - datetime.timedelta(days=2)
        self.item(shelf="", episodes_watched=1, episode_numbers=[24], watched_date=finished)

        services.apply(self.job)

        viewing.refresh_from_db()
        self.assertEqual(timezone.localdate(viewing.watched_date), finished)

    def test_a_season_with_an_episode_still_to_come_is_not_logged_watched(self):
        last = TvEpisode.objects.get(season=self.season, episode_number=24)
        last.air_date = timezone.localdate() + datetime.timedelta(days=7)
        last.save()
        self.item(episodes_watched=23, episodes_total=24)

        services.apply(self.job)

        self.assertFalse(TvWatch.objects.filter(user=self.user, season=self.season).exists())

    def test_a_row_that_says_something_short_of_its_season_still_says_it(self):
        self.item(episodes_watched=12, episodes_total=12, rating=4.0)

        services.apply(self.job)

        self.assertEqual(TvWatch.objects.get(user=self.user, season=self.season).rating, 4.0)

    def test_a_standing_the_member_set_by_hand_is_left_where_they_put_it(self):
        TvProgress.objects.create(user=self.user, show=self.show, state=TvProgress.WATCHING)
        self.item(shelf="dropped", season=None, show=self.show)

        services.apply(self.job)

        # Both words name the progress axis, so the file is refused there: "dropped" must not move
        # a reached standing.
        self.assertEqual(
            TvProgress.objects.get(user=self.user, show=self.show).state,
            TvProgress.WATCHING,
        )

    def test_a_list_saying_wishlist_reaches_past_a_standing_they_already_hold(self):
        # The two axes are independent: a hand-set "watching" must not swallow the list's "I mean
        # to watch this".
        TvProgress.objects.create(user=self.user, show=self.show, state=TvProgress.WATCHING)
        self.item(shelf="watchlist", season=None, show=self.show)

        services.apply(self.job)

        self.assertTrue(TvWatchlist.objects.filter(user=self.user, show=self.show).exists())
        self.assertEqual(
            TvProgress.objects.get(user=self.user, show=self.show).state,
            TvProgress.WATCHING,
        )

    def test_a_grade_the_member_already_gave_a_season_is_not_overwritten(self):
        TvWatch.objects.create(
            user=self.user, season=self.season, watched_date=timezone.now(), rating=2.0
        )
        self.item(rating=5.0, review="Theirs.")

        services.apply(self.job)

        watch = TvWatch.objects.get(user=self.user, season=self.season)
        self.assertEqual(watch.rating, 2.0)
        self.assertEqual(watch.review, "Theirs.")

    def test_a_season_review_arrives_whole_up_to_what_an_import_keeps(self):
        self.item(review="w" * 3000)

        services.apply(self.job)

        self.assertEqual(TvWatch.objects.get(user=self.user, season=self.season).review, "w" * 3000)

    def test_a_list_saying_wishlist_lands_on_the_watchlist_and_not_on_progress(self):
        self.item(shelf="watchlist", season=None, show=self.show)

        services.apply(self.job)

        # An intention has a table of its own: no state on the progress axis to fall through to.
        self.assertTrue(TvWatchlist.objects.filter(user=self.user, show=self.show).exists())
        self.assertFalse(TvProgress.objects.filter(user=self.user, show=self.show).exists())

    def test_a_series_dropped_part_way_keeps_how_far_they_got(self):
        self.item(shelf="dropped", episodes_watched=19, episodes_total=24)

        services.apply(self.job)

        # The list is the only place that progress is written down.
        self.assertEqual(TvWatch.objects.filter(user=self.user, episode__isnull=False).count(), 19)
        # Only a whole series is given up on.
        self.assertEqual(
            TvProgress.objects.get(user=self.user, show=self.show).state, TvProgress.DROPPED
        )
        self.assertNotEqual(
            TvProgress.objects.get(user=self.user, season=self.season).state,
            TvProgress.DROPPED,
        )
        self.assertFalse(TvWatch.objects.filter(user=self.user, season=self.season).exists())

    def test_a_series_only_planned_ticks_nothing_off(self):
        self.item(shelf="watchlist", episodes_watched=0, episodes_total=24)

        services.apply(self.job)

        self.assertFalse(TvWatch.objects.filter(user=self.user).exists())


class CorrectionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("member", password="x")
        cls.job = ImportJob.objects.create(
            user=cls.user, source="letterboxd", state=ImportJob.REVIEW, total=1
        )
        cls.item = ImportItem.objects.create(
            job=cls.job,
            source_ref="chernobyl::2019",
            kind="movie",
            title="Chernobyl",
            year=2019,
            state=ImportItem.UNMATCHED,
        )

    def connector(self, **answers):
        connector = Mock()
        connector.search_movie.return_value = []
        connector.search_tv.return_value = []
        for name, value in answers.items():
            getattr(connector, name).return_value = value
        return connector

    def test_both_catalogues_are_offered_with_the_rows_own_kind_first(self):
        connector = self.connector(
            search_movie=[
                {"id": 700002, "title": "Chernobyl Diaries", "release_date": "2012-05-25"}
            ],
            search_tv=[{"id": 87108, "name": "Chernobyl", "first_air_date": "2019-05-06"}],
        )

        with patch.object(services, "TMDbConnector", return_value=connector):
            offered = services.candidates(self.item, "Chernobyl", year=2019)

        self.assertEqual([card["kind"] for card in offered], ["movie", "tv"])
        self.assertEqual(offered[1]["tmdb_id"], 87108)

    def test_the_year_the_export_gave_is_on_the_question(self):
        connector = self.connector(
            search_movie=[{"id": 22319, "title": "Mother", "release_date": "2009-05-28"}]
        )

        with patch.object(services, "TMDbConnector", return_value=connector):
            services.candidates(self.item, "Mother", year=2009)

        connector.search_movie.assert_called_with("Mother", year=2009)

    def test_a_year_that_offers_nothing_is_dropped_rather_than_emptying_the_page(self):
        connector = self.connector()
        connector.search_movie.side_effect = [
            [],
            [{"id": 949, "title": "Heat", "release_date": "1995-12-15"}],
        ]

        with patch.object(services, "TMDbConnector", return_value=connector):
            offered = services.candidates(self.item, "Heat", year=2019)

        self.assertEqual(offered[0]["tmdb_id"], 949)

    def test_picking_a_series_for_a_row_the_file_called_a_film_makes_it_one(self):
        with patch("tv.services.catalogue.TMDbConnector") as connector_cls:
            connector_cls.return_value.get_tv_details.return_value = {
                "id": 87108,
                "name": "Chernobyl",
                "overview": "",
                "first_air_date": "2019-05-06",
                "seasons": [{"season_number": 1, "name": "Season 1", "episode_count": 5}],
                "external_ids": {},
            }
            done = services.choose(self.item, 87108, "tv")

        self.item.refresh_from_db()
        self.assertTrue(done)
        self.assertEqual(self.item.kind, "tv")
        self.assertEqual(self.item.show.tmdb_id, 87108)
        self.assertIsNone(self.item.movie)
        self.assertEqual(self.item.state, ImportItem.MATCHED)

    def test_a_kind_nobody_offered_leaves_the_row_the_one_it_has(self):
        with patch("movies.services.TMDbConnector") as connector_cls:
            connector_cls.return_value.get_movie_details.return_value = {
                "id": 949,
                "title": "Heat",
                "overview": "",
                "release_date": "1995-12-15",
            }
            services.choose(self.item, 949, "person")

        self.item.refresh_from_db()
        self.assertEqual(self.item.kind, "movie")
        self.assertEqual(self.item.movie.tmdb_id, 949)


class BackfillTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("member", password="x")
        cls.movie = Movie.objects.create(tmdb_id=1, title="Heat", overview="", tmdb_poster_path="")
        cls.job = ImportJob.objects.create(user=cls.user, source="letterboxd", total=1)
        ImportItem.objects.create(
            job=cls.job,
            source_ref="heat::1995",
            kind="movie",
            title="Heat",
            movie=cls.movie,
            shelf="watched",
            state=ImportItem.MATCHED,
            selected=True,
        )

    def test_the_note_exists_and_is_marked_as_a_record(self):
        services.apply(self.job)

        entry = Watched.objects.get(user=self.user)
        self.assertIsNotNone(entry.activity)
        # Real enough for the account and outbox to serve, marked so no feed carries it.
        self.assertTrue(entry.activity.backfilled)

    def test_a_row_giving_no_day_leaves_the_viewing_undated(self):
        services.apply(self.job)

        entry = Watched.objects.get(user=self.user)
        self.assertIsNone(entry.watched_date)
        self.assertEqual(entry.watched_precision, "unknown")


class MatcherContractTests(TestCase):
    def test_an_item_reads_back_as_the_entry_it_came_from(self):
        user = get_user_model().objects.create_user("member", password="x")
        job = services.start(user, "mal", mal_gz(anime(1, my_score=8, my_status="Completed")))
        item = job.items.first()

        entry = services._entry_of(item)

        self.assertEqual(entry.ids, {"mal": "1"})
        self.assertEqual(entry.rating, 4.0)
        self.assertEqual(entry.shelf, "watched")
        self.assertFalse(entry.is_movie)

    def test_the_matcher_it_builds_by_default_is_the_real_one(self):
        self.assertIsInstance(Matcher(), Matcher)


class ViewingByViewingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("member", password="x")
        cls.movie = Movie.objects.create(
            tmdb_id=949, title="Heat", overview="", tmdb_poster_path=""
        )

    def item(self, viewings, **fields):
        job = ImportJob.objects.create(user=self.user, source="jellyfin", total=1)
        return ImportItem.objects.create(
            job=job,
            source_ref="movie:1",
            kind="movie",
            title="Heat",
            movie=self.movie,
            shelf="watched",
            viewings=viewings,
            state=ImportItem.MATCHED,
            selected=True,
            **fields,
        )

    def days(self):
        days = [
            timezone.localtime(entry.watched_date).date() if entry.watched_date else None
            for entry in Watched.objects.filter(user=self.user, movie=self.movie)
        ]
        return sorted(days, key=lambda day: (day is not None, day or datetime.date.min))

    def logged(self, when=None, precision="day", **fields):
        return Watched.objects.create(
            user=self.user,
            movie=self.movie,
            watched_date=timezone.make_aware(when) if when else None,
            watched_precision=precision,
            **fields,
        )

    def test_every_viewing_is_a_viewing_of_its_own_and_the_grade_lands_once(self):
        item = self.item([["11", "2021-10-29"], ["22", "2021-11-09"]], rating=4.0)

        services.apply(item.job)

        self.assertEqual(self.days(), [datetime.date(2021, 10, 29), datetime.date(2021, 11, 9)])
        rows = Watched.objects.filter(user=self.user, movie=self.movie)
        self.assertEqual(sorted(rows.values_list("source_ref", flat=True)), ["11", "22"])
        self.assertEqual(rows.exclude(rating=None).count(), 1)
        item.refresh_from_db()
        self.assertEqual(item.state, ImportItem.APPLIED)
        self.assertEqual(item.outcome, "Logged 2 viewings.")

    def imported(self, diary):
        job = services.start(self.user, "letterboxd", letterboxd_zip(**{"diary.csv": diary}))
        matcher = Mock()
        matcher.match.return_value = Match(movie=self.movie, certain=True)
        services.scan(job, matcher=matcher)
        services.apply(job)
        return job.items.get()

    def test_a_letterboxd_rewatch_is_a_viewing_of_its_own_counted_in_its_year(self):
        # A title so long the day falls past what a reference holds.
        for name in ("Heat", "Heat " * 60):
            with self.subTest(name=name[:10]):
                Watched.all_viewings.filter(user=self.user).delete()
                diary = REWATCHED_CSV.replace("Heat", name)
                item = self.imported(diary)
                again = self.imported(diary)

                self.assertEqual(
                    self.days(), [datetime.date(2019, 12, 1), datetime.date(2026, 3, 14)]
                )
                self.assertEqual(item.outcome, "Logged 2 viewings.")
                self.assertEqual(again.state, ImportItem.UNCHANGED)
                graded = Watched.objects.filter(user=self.user).exclude(rating=None)
                self.assertEqual(list(graded.values_list("rating", flat=True)), [4.5])
                self.assertEqual(
                    [movie for movie, _seen in films_seen(self.user, 2026)], [self.movie]
                )

    def test_a_viewing_an_older_letterboxd_import_filed_is_not_written_again(self):
        self.logged(
            datetime.datetime(2019, 12, 1), source="letterboxd", source_ref="heat::1995", rating=3
        )

        item = self.imported(REWATCHED_CSV)

        self.assertEqual(self.days(), [datetime.date(2019, 12, 1), datetime.date(2026, 3, 14)])
        self.assertEqual(item.outcome, "Logged 1 viewing.")
        self.assertEqual(Watched.objects.exclude(rating=None).get().rating, 3)

    def test_the_same_export_read_again_writes_nothing(self):
        services.apply(self.item([["11", "2021-10-29"], ["22", None]]).job)

        again = self.item([["11", "2021-10-29"], ["22", None]])
        services.apply(again.job)

        self.assertEqual(Watched.objects.filter(user=self.user).count(), 1)
        again.refresh_from_db()
        self.assertEqual(again.state, ImportItem.UNCHANGED)

    def test_a_viewing_already_logged_here_stands_for_one_arriving_and_no_more(self):
        evening = datetime.date(2021, 10, 29)
        cases = [
            # (already logged, arriving, days afterwards)
            (
                [(datetime.datetime(2021, 10, 29, 21), "day")],
                [["11", "2021-10-29"], ["12", "2021-10-29"], ["22", "2021-11-09"]],
                [evening, datetime.date(2021, 11, 9)],
            ),
            (
                [(datetime.datetime(2021, 10, 29, 21), "day")],
                [["0", None], ["11", "2021-10-29"]],
                [evening],
            ),
            (
                [(None, "unknown")],
                [["11", "2021-10-29"], ["22", "2021-11-09"]],
                [evening, datetime.date(2021, 11, 9)],
            ),
            (
                [(datetime.datetime(2021, 10, 1), "month")],
                [["11", "2021-10-29"]],
                [datetime.date(2021, 10, 1)],
            ),
            (
                [(datetime.datetime(2021, 1, 1), "year")],
                [["11", "2021-10-29"]],
                [datetime.date(2021, 1, 1)],
            ),
            ([], [["0", None], ["1", None]], [None]),
        ]
        for logged, arriving, afterwards in cases:
            with self.subTest(logged=logged, arriving=arriving):
                Watched.all_viewings.filter(user=self.user).delete()
                for when, precision in logged:
                    self.logged(when, precision)

                services.apply(self.item(arriving).job)

                self.assertEqual(self.days(), afterwards)

    def test_a_viewing_already_filed_under_another_film_is_not_written_again(self):
        other = Movie.objects.create(tmdb_id=1, title="Thief", overview="", tmdb_poster_path="")
        Watched.objects.create(
            user=self.user,
            movie=other,
            watched_precision="unknown",
            source="jellyfin",
            source_ref="11",
            removed_at=timezone.now(),
        )
        item = self.item([["11", "2021-10-29"]])

        services.apply(item.job)

        item.refresh_from_db()
        self.assertEqual(item.state, ImportItem.UNCHANGED)
        self.assertFalse(Watched.objects.filter(user=self.user, movie=self.movie).exists())

    def test_a_viewing_the_member_took_back_stays_taken_back(self):
        services.apply(self.item([["11", "2021-10-29"]]).job)
        Watched.objects.filter(user=self.user).update(removed_at=timezone.now())

        services.apply(self.item([["11", "2021-10-29"]]).job)

        self.assertFalse(Watched.objects.filter(user=self.user).exists())


class EpisodeByEpisodeTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("member", password="x")
        cls.show = TvShow.objects.create(tmdb_id=95396, title="Severance")
        cls.season = TvSeason.objects.create(show=cls.show, season_number=1, episode_count=3)
        for number in range(1, 4):
            TvEpisode.objects.create(season=cls.season, episode_number=number, name=f"E{number}")

    def setUp(self):
        self.job = ImportJob.objects.create(user=self.user, source="jellyfin", total=1)

    def season_item(self, days, **fields):
        return ImportItem.objects.create(
            job=self.job,
            source_ref="season:7:1",
            kind="tv",
            title="Severance",
            show=self.show,
            season=self.season,
            shelf="",
            season_number=1,
            episodes_watched=len(days),
            episode_numbers=sorted(int(number) for number in days),
            episode_days=days,
            state=ImportItem.MATCHED,
            selected=True,
            **fields,
        )

    def show_item(self, **fields):
        return ImportItem.objects.create(
            job=self.job,
            source_ref="show:7",
            kind="tv",
            title="Severance",
            show=self.show,
            state=ImportItem.MATCHED,
            selected=True,
            **fields,
        )

    def ticked_on(self):
        return {
            watch.episode.episode_number: timezone.localtime(watch.watched_date).date()
            for watch in TvWatch.objects.filter(user=self.user, episode__isnull=False)
        }

    def test_each_episode_is_ticked_on_its_own_day(self):
        self.season_item({"1": "2022-02-18", "2": "2025-01-17"})

        services.apply(self.job)

        self.assertEqual(
            self.ticked_on(), {1: datetime.date(2022, 2, 18), 2: datetime.date(2025, 1, 17)}
        )

    def test_part_of_a_season_gets_no_viewing_and_its_grade_is_said_to_be_left_out(self):
        item = self.season_item({"1": "2022-02-18"}, rating=4.0, review="Eerie.")

        services.apply(self.job)

        self.assertFalse(TvWatch.objects.filter(user=self.user, season=self.season).exists())
        item.refresh_from_db()
        self.assertIn("rating and review were left out", item.outcome)

    def test_a_finished_season_takes_its_grade_on_the_day_of_its_last_episode(self):
        self.season_item(
            {"1": "2022-02-18", "2": "2022-02-25", "3": "2022-03-04"},
            rating=4.5,
            review="Eerie.",
            spoiler=True,
        )

        services.apply(self.job)

        watch = TvWatch.objects.get(user=self.user, season=self.season)
        self.assertEqual(watch.rating, 4.5)
        self.assertTrue(watch.spoiler)
        self.assertEqual(timezone.localtime(watch.watched_date).date(), datetime.date(2022, 3, 4))

    def test_a_season_marked_whole_ticks_every_episode_keeping_the_days_it_knows(self):
        self.season_item({"1": "2022-02-18"}, episode_ratings={"2": 4.0})
        ImportItem.objects.filter(job=self.job).update(
            shelf="watched", watched_date=datetime.date(2022, 3, 1), episode_numbers=[],
            episodes_watched=0, whole=True,
        )  # fmt: skip

        services.apply(self.job)

        marked = datetime.date(2022, 3, 1)
        self.assertEqual(self.ticked_on(), {1: datetime.date(2022, 2, 18), 2: marked, 3: marked})
        self.assertEqual(TvWatch.objects.get(user=self.user, episode__episode_number=2).rating, 4.0)
        self.assertTrue(TvWatch.objects.filter(user=self.user, season=self.season).exists())

    def test_a_graded_episode_keeps_its_grade(self):
        self.season_item({"1": "2022-02-18", "2": None}, episode_ratings={"2": 4.5})

        services.apply(self.job)

        graded = TvWatch.objects.get(user=self.user, episode__episode_number=2)
        self.assertEqual(graded.rating, 4.5)
        self.assertEqual(TvWatch.objects.filter(user=self.user, episode__isnull=False).count(), 2)

    def test_an_unfinished_series_is_dropped_and_its_grade_left_out(self):
        self.season_item({"1": "2022-02-18"})
        item = self.show_item(shelf="dropped", rating=3.0)

        services.apply(self.job)

        self.assertEqual(
            TvProgress.objects.get(user=self.user, show=self.show, derived=False).state,
            TvProgress.DROPPED,
        )
        self.assertFalse(TvWatch.objects.filter(user=self.user, show=self.show).exists())
        item.refresh_from_db()
        self.assertIn("rating was left out", item.outcome)

    def test_a_finished_series_is_not_dropped_and_takes_its_grade(self):
        self.season_item({"1": "2022-02-18", "2": "2022-02-25", "3": "2022-03-04"})
        self.show_item(shelf="dropped", rating=3.0)

        services.apply(self.job)

        self.assertFalse(
            TvProgress.objects.filter(
                user=self.user, show=self.show, state=TvProgress.DROPPED
            ).exists()
        )
        self.assertEqual(TvWatch.objects.get(user=self.user, show=self.show).rating, 3.0)

    def test_a_series_row_that_only_reports_a_left_out_grade_is_not_counted_as_added(self):
        self.season_item({"1": "2022-02-18"})
        item = self.show_item(shelf="", rating=3.0)

        services.apply(self.job)

        item.refresh_from_db()
        self.assertEqual(item.state, ImportItem.UNCHANGED)
        self.assertIn("rating was left out", item.outcome)

    def test_a_finished_series_is_never_called_dropped(self):
        self.season_item({"1": "2022-02-18", "2": "2022-02-25", "3": "2022-03-04"})
        self.show_item(shelf="dropped")

        services.apply(self.job)

        self.assertFalse(
            TvProgress.objects.filter(
                user=self.user, show=self.show, state=TvProgress.DROPPED
            ).exists()
        )

    def test_a_review_filling_a_viewing_already_there_keeps_its_spoiler_warning(self):
        TvWatch.objects.create(
            user=self.user, season=self.season, rating=4.0, watched_precision="unknown"
        )
        self.season_item(
            {"1": "2022-02-18", "2": "2022-02-25", "3": "2022-03-04"},
            review="The twist is X.",
            spoiler=True,
            language="en",
        )

        services.apply(self.job)

        watch = TvWatch.objects.get(user=self.user, season=self.season)
        self.assertEqual(
            (watch.rating, watch.review, watch.spoiler, watch.language),
            (4.0, "The twist is X.", True, "en"),
        )

    def test_a_watching_typed_turns_watched_once_an_import_finishes_the_season(self):
        set_progress(self.user, self.season, TvProgress.WATCHING)
        set_progress(self.user, self.show, TvProgress.WATCHING)
        self.season_item(
            {"1": "2022-02-18", "2": "2022-02-25", "3": "2022-03-04"}, episode_ratings={"2": 4.0}
        )

        services.apply(self.job)

        standings = TvProgress.objects.live().filter(user=self.user)
        self.assertEqual(
            sorted((bool(row.season_id), row.state) for row in standings),
            [(False, TvProgress.WATCHED), (True, TvProgress.WATCHED)],
        )

    def test_a_finished_season_read_again_is_not_counted_as_added(self):
        days = {"1": "2022-02-18", "2": "2022-02-25", "3": "2022-03-04"}
        self.season_item(days, rating=4.5)
        services.apply(self.job)

        self.job = ImportJob.objects.create(user=self.user, source="jellyfin", total=1)
        again = self.season_item(days, rating=4.5)
        services.apply(self.job)

        again.refresh_from_db()
        self.assertEqual(again.state, ImportItem.UNCHANGED)

    def test_an_episode_the_member_took_back_stays_taken_back(self):
        cases = [
            # (episode days, episode grades, season grade)
            ({"1": "2022-02-18", "2": "2022-02-25"}, {}, None),
            ({"1": "2022-02-18", "2": "2022-02-25"}, {"2": 4.0}, None),
            ({"1": "2022-02-18", "2": "2022-02-25", "3": "2022-03-04"}, {}, 4.5),
        ]
        for days, grades, rating in cases:
            with self.subTest(days=days, grades=grades, rating=rating):
                TvWatch.all_viewings.filter(user=self.user).delete()
                TvWatchRemoval.objects.filter(user=self.user).delete()
                TvProgress.objects.filter(user=self.user).delete()
                self.job = ImportJob.objects.create(user=self.user, source="jellyfin", total=1)
                self.season_item(days, episode_ratings=grades, rating=rating)
                services.apply(self.job)
                second = self.season.episodes.get(episode_number=2)
                # Past the hour in which taking it back would destroy it outright.
                long_ago = timezone.now() - datetime.timedelta(days=2)
                TvWatch.objects.filter(user=self.user, episode=second).update(created_at=long_ago)
                FediActivity.objects.filter(
                    pk__in=TvWatch.objects.filter(user=self.user, episode=second).values("activity")
                ).update(created_at=long_ago)
                unmark_watched(self.user, second)

                self.job = ImportJob.objects.create(user=self.user, source="jellyfin", total=1)
                again = self.season_item(days, episode_ratings=grades, rating=rating)
                services.apply(self.job)

                again.refresh_from_db()
                self.assertEqual(again.outcome, str(Held.TAKEN_BACK.label))
                self.assertFalse(TvWatch.objects.filter(user=self.user, episode=second))

    def test_another_source_calling_a_finished_series_dropped_does_not_drop_it(self):
        self.season_item({"1": "2022-02-18", "2": "2022-02-25", "3": "2022-03-04"})
        services.apply(self.job)

        self.job = ImportJob.objects.create(user=self.user, source="mal", total=1)
        self.show_item(shelf="dropped", rating=2.0)
        services.apply(self.job)

        self.assertFalse(
            TvProgress.objects.filter(
                user=self.user, show=self.show, state=TvProgress.DROPPED
            ).exists()
        )
        self.assertEqual(TvWatch.objects.get(user=self.user, show=self.show).rating, 2.0)
