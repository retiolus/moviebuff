"""What Wikidata is allowed to file about the titles held here, and when.

The client is faked at the connector, so these say what this server does with
an answer: which identifiers it keeps, which it refuses to choose between, what
it leaves to better sources, and how long an item has to have stood unedited
before any of it is believed.
"""

from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from connectors.wikidata_connector import BATCH, WikidataBusy, WikidataError, WikidataItem
from moviebuff import tasks, wikidata_ids
from moviebuff.catalogues import MOVIE, SOURCE_MAPPING, SOURCE_PEER, SOURCE_TMDB, TV
from moviebuff.wikidata_ids import RECHECK_AFTER, SETTLED_AFTER, is_due, sweep
from movies.models import Movie, MovieExternalId
from movies.selectors import resolve_movie
from movies.services import movie_read
from movies.services import remember_external_id as remember_movie_id
from tv.models import TvExternalId, TvSeason, TvShow
from tv.services.catalogue import show_read
from tv.services.external_ids import remember_external_id as remember_tv_id


class FakeConnector:
    """Answers from a table, and keeps every question it was asked."""

    def __init__(self, answers=None, raises=()):
        self.answers = answers or {}
        self.raises = list(raises)
        self.asked = []

    def items_for(self, kind, numbers):
        numbers = sorted(numbers)
        self.asked.append((kind, numbers))
        if self.raises:
            raise self.raises.pop(0)
        held = self.answers.get(kind, {})
        return {number: held[number] for number in numbers if number in held}


def item(qid, *, age=timedelta(days=3), **claims):
    return WikidataItem(
        qid=qid,
        modified=timezone.now() - age,
        claims={prop: tuple(values) for prop, values in claims.items()},
    )


def film(tmdb_id, **fields):
    return Movie.objects.create(
        tmdb_id=tmdb_id, title=f"Film {tmdb_id}", overview="", tmdb_poster_path="", **fields
    )


def ids_of(movie):
    return dict(movie.external_ids.values_list("provider", "value"))


GLADIATOR = item(
    "Q128518",
    P345=["tt0172495"],
    P6127=["gladiator-2000"],
    P12196=["419"],
    P4529=["1293530"],
    P5732=["8077"],
    P8013=["movies/gladiator-2000"],
    P1258=["m/gladiator"],
    P1712=["movie/gladiator"],
    P1265=["24944"],
    P2603=["4537"],
    P214=["183142349", "316752047"],
)


class FilingTests(TestCase):
    def test_a_settled_item_gives_the_film_every_identifier_it_carries(self):
        gladiator = film(98)

        report = sweep(connector=FakeConnector({MOVIE: {98: [GLADIATOR]}}))

        gladiator.refresh_from_db()
        self.assertEqual(gladiator.imdb_id, "tt0172495")
        self.assertEqual(
            set(gladiator.external_ids.values_list("provider", "value")),
            {
                ("wikidata", "Q128518"),
                ("letterboxd", "gladiator-2000"),
                ("tvdb", "419"),
                ("douban", "1293530"),
                ("bangumi", "8077"),
                ("trakt", "gladiator-2000"),
                ("rottentomatoes", "gladiator"),
                ("metacritic", "gladiator"),
                ("allocine", "24944"),
                # Kept under its property's number, and with every value it has:
                # none of them is published, and any of them names the film.
                ("P2603", "4537"),
                ("P214", "183142349"),
                ("P214", "316752047"),
            },
        )
        self.assertEqual(set(gladiator.external_ids.values_list("source", flat=True)), {"wikidata"})
        self.assertEqual(report.titles, 1)

    def test_any_identifier_kept_names_the_film(self):
        # Including one this server has no address for: it is kept to be
        # recognised by, whatever becomes of the catalogue that issued it.
        gladiator = film(98)

        sweep(connector=FakeConnector({MOVIE: {98: [GLADIATOR]}}))

        self.assertEqual(resolve_movie("P2603", "4537"), gladiator)
        self.assertEqual(resolve_movie("wikidata", "Q128518"), gladiator)

    def test_a_series_is_given_its_own_and_nothing_goes_to_its_seasons(self):
        show = TvShow.objects.create(tmdb_id=1396, title="Breaking Bad")
        season = TvSeason.objects.create(show=show, season_number=1)
        answer = item(
            "Q1079",
            P345=["tt0903747"],
            P4835=["81189"],
            P8600=["169"],
            P8013=["shows/breaking-bad"],
            P1258=["tv/breaking_bad"],
            P3138=["2154"],
        )

        sweep(connector=FakeConnector({TV: {1396: [answer]}}))

        self.assertEqual(
            dict(show.external_ids.values_list("provider", "value")),
            {
                "wikidata": "Q1079",
                "imdb": "tt0903747",
                "tvdb": "81189",
                "tvmaze": "169",
                "trakt": "breaking-bad",
                "rottentomatoes": "breaking_bad",
                "P3138": "2154",
            },
        )
        self.assertFalse(season.external_ids.exists())

    def test_a_title_answered_for_is_asked_about_again_in_a_month(self):
        gladiator = film(98)

        sweep(connector=FakeConnector({MOVIE: {98: [GLADIATOR]}}))

        gladiator.refresh_from_db()
        self.assertAlmostEqual(
            gladiator.wikidata_due_at, timezone.now() + RECHECK_AFTER, delta=timedelta(minutes=1)
        )
        self.assertFalse(is_due(gladiator))

    def test_a_title_wikidata_does_not_have_is_asked_about_again_in_a_month_too(self):
        nameless = film(4242)

        report = sweep(connector=FakeConnector())

        nameless.refresh_from_db()
        self.assertFalse(is_due(nameless))
        self.assertFalse(nameless.external_ids.exists())
        self.assertEqual(report.missing, 1)

    def test_a_title_with_no_tmdb_number_is_never_asked_about(self):
        Movie.objects.create(title="From a peer", overview="", tmdb_poster_path="")
        connector = FakeConnector()

        sweep(connector=connector)

        self.assertEqual(connector.asked, [])


class TheDayRuleTests(TestCase):
    """An item is believed only once it has stood a day without an edit."""

    def test_an_item_edited_within_the_day_files_nothing(self):
        gladiator = film(98)
        fresh = item("Q128518", age=timedelta(hours=2), P6127=["gladiator-2000"])

        report = sweep(connector=FakeConnector({MOVIE: {98: [fresh]}}))

        gladiator.refresh_from_db()
        self.assertFalse(gladiator.external_ids.exists())
        self.assertEqual(report.deferred, 1)

    def test_it_is_asked_about_again_the_moment_it_has_stood_a_day(self):
        gladiator = film(98)
        fresh = item("Q128518", age=timedelta(hours=2))

        sweep(connector=FakeConnector({MOVIE: {98: [fresh]}}))

        gladiator.refresh_from_db()
        self.assertEqual(gladiator.wikidata_due_at, fresh.modified + SETTLED_AFTER)
        self.assertFalse(is_due(gladiator))
        self.assertTrue(is_due(gladiator, now=fresh.modified + SETTLED_AFTER))

    def test_an_item_whose_edit_date_is_unknown_is_not_believed(self):
        gladiator = film(98)
        undated = WikidataItem(qid="Q128518", modified=None, claims={"P6127": ("x",)})

        report = sweep(connector=FakeConnector({MOVIE: {98: [undated]}}))

        self.assertFalse(gladiator.external_ids.exists())
        self.assertEqual(report.deferred, 1)

    def test_an_item_a_day_old_is_believed(self):
        gladiator = film(98)
        settled = item("Q128518", age=SETTLED_AFTER + timedelta(minutes=1))

        sweep(connector=FakeConnector({MOVIE: {98: [settled]}}))

        self.assertEqual(ids_of(gladiator), {"wikidata": "Q128518"})


class NothingGuessedTests(TestCase):
    def test_a_number_two_items_carry_names_neither(self):
        gladiator = film(98)

        report = sweep(connector=FakeConnector({MOVIE: {98: [item("Q1"), item("Q2")]}}))

        gladiator.refresh_from_db()
        self.assertFalse(gladiator.external_ids.exists())
        self.assertFalse(is_due(gladiator))
        self.assertEqual(report.ambiguous, 1)

    def test_an_item_carrying_two_titles_numbers_names_neither(self):
        first, second = film(98), film(99)

        report = sweep(connector=FakeConnector({MOVIE: {98: [GLADIATOR], 99: [GLADIATOR]}}))

        self.assertFalse(first.external_ids.exists())
        self.assertFalse(second.external_ids.exists())
        self.assertEqual(report.ambiguous, 2)

    def test_nor_does_one_already_paired_here_with_another_title(self):
        # The same thing asked about in two batches.
        other = film(97)
        sweep(connector=FakeConnector({MOVIE: {97: [item("Q128518")]}}))
        gladiator = film(98)

        report = sweep(connector=FakeConnector({MOVIE: {98: [GLADIATOR]}}))

        self.assertFalse(gladiator.external_ids.exists())
        self.assertEqual(resolve_movie("wikidata", "Q128518"), other)
        self.assertEqual(report.ambiguous, 1)

    def test_a_series_anime_numbers_are_kept_but_never_as_the_series_own(self):
        # Wikidata's is usually the first season's, which the anime tables place
        # on that season; filed on the series, it would answer for all of it.
        show = TvShow.objects.create(tmdb_id=37854, title="One Piece")
        answer = item("Q673", P4086=["21"], P5646=["69"])

        sweep(connector=FakeConnector({TV: {37854: [answer]}}))

        self.assertEqual(
            set(show.external_ids.values_list("provider", "value")),
            {("wikidata", "Q673"), ("P4086", "21"), ("P5646", "69")},
        )

    def test_a_catalogue_given_two_values_takes_neither(self):
        gladiator = film(98)
        answer = item("Q128518", P6127=["gladiator-2000", "gladiator"])

        sweep(connector=FakeConnector({MOVIE: {98: [answer]}}))

        self.assertNotIn("letterboxd", ids_of(gladiator))

    def test_a_value_naming_another_kind_of_page_is_not_taken(self):
        # Trakt's series, Rotten Tomatoes' series and a page below a film's are
        # not the film, whatever item they hang off.
        gladiator = film(98)
        answer = item(
            "Q128518",
            P8013=["shows/gladiator"],
            P1258=["tv/gladiator"],
            P1712=["movie/gladiator/critic-reviews"],
        )

        sweep(connector=FakeConnector({MOVIE: {98: [answer]}}))

        self.assertEqual(ids_of(gladiator), {"wikidata": "Q128518"})


class RankTests(TestCase):
    """Wikidata fills gaps; it overturns no better source, and beats a peer."""

    def test_tmdbs_imdb_number_on_the_row_is_never_replaced(self):
        gladiator = film(98, imdb_id="tt0172495")

        sweep(connector=FakeConnector({MOVIE: {98: [item("Q1", P345=["tt9999999"])]}}))

        gladiator.refresh_from_db()
        self.assertEqual(gladiator.imdb_id, "tt0172495")

    def test_an_imdb_number_another_film_holds_is_not_given_twice(self):
        film(1, imdb_id="tt0172495")
        gladiator = film(98)

        sweep(connector=FakeConnector({MOVIE: {98: [item("Q1", P345=["tt0172495"])]}}))

        gladiator.refresh_from_db()
        self.assertEqual(gladiator.imdb_id, "")

    def test_a_correspondence_table_keeps_what_it_said(self):
        # Neither by taking its number from another film, nor by giving this one
        # a second number at a catalogue the table has already numbered it at.
        gladiator, other = film(98), film(99)
        remember_movie_id(other, "mal", "43", source=SOURCE_MAPPING)
        remember_movie_id(gladiator, "anidb", "7", source=SOURCE_MAPPING)
        answer = item("Q1", P4086=["43"], P5646=["8"])

        sweep(connector=FakeConnector({MOVIE: {98: [answer]}}))

        self.assertEqual(resolve_movie("mal", "43"), other)
        self.assertIsNone(resolve_movie("anidb", "8"))
        self.assertEqual(resolve_movie("anidb", "7"), gladiator)

    def test_tmdb_keeps_what_it_said_about_a_series(self):
        show = TvShow.objects.create(tmdb_id=1396, title="Breaking Bad")
        remember_tv_id(show, "tvdb", "81189", source=SOURCE_TMDB)

        sweep(connector=FakeConnector({TV: {1396: [item("Q1079", P4835=["999"])]}}))

        self.assertEqual(
            list(show.external_ids.filter(provider="tvdb").values_list("value", "source")),
            [("81189", SOURCE_TMDB)],
        )

    def test_it_takes_over_what_only_a_peer_said(self):
        gladiator, other = film(98), film(99)
        remember_movie_id(other, "letterboxd", "gladiator-2000", source=SOURCE_PEER)

        sweep(connector=FakeConnector({MOVIE: {98: [item("Q1", P6127=["gladiator-2000"])]}}))

        self.assertEqual(resolve_movie("letterboxd", "gladiator-2000"), gladiator)
        self.assertEqual(
            MovieExternalId.objects.get(provider="letterboxd").source, wikidata_ids.SOURCE_WIKIDATA
        )


class LatestWordTests(TestCase):
    """Wikidata's word is only ever its latest one."""

    def test_what_it_no_longer_says_goes_and_what_others_said_stays(self):
        gladiator = film(98)
        remember_movie_id(gladiator, "mal", "43", source=SOURCE_MAPPING)
        sweep(connector=FakeConnector({MOVIE: {98: [item("Q128518", P6127=["gladiator"])]}}))
        Movie.objects.filter(pk=gladiator.pk).update(wikidata_due_at=None)

        corrected = item("Q128518", P6127=["gladiator-2000"])
        sweep(connector=FakeConnector({MOVIE: {98: [corrected]}}))

        self.assertEqual(
            set(gladiator.external_ids.values_list("provider", "value")),
            {("wikidata", "Q128518"), ("letterboxd", "gladiator-2000"), ("mal", "43")},
        )


class RunTests(TestCase):
    def test_a_busy_service_ends_a_run_that_does_not_wait_and_marks_nothing(self):
        gladiator = film(98)
        connector = FakeConnector({MOVIE: {98: [GLADIATOR]}}, raises=[WikidataBusy(30)])

        report = sweep(connector=connector)

        gladiator.refresh_from_db()
        self.assertTrue(is_due(gladiator))
        self.assertFalse(gladiator.external_ids.exists())
        self.assertIn("30", report.stopped)
        self.assertEqual(len(connector.asked), 1)

    def test_a_run_that_waits_does_so_for_as_long_as_asked_and_asks_again(self):
        gladiator = film(98)
        connector = FakeConnector({MOVIE: {98: [GLADIATOR]}}, raises=[WikidataBusy(30)])
        waited = []

        sweep(connector=connector, wait=waited.append)

        self.assertEqual(waited, [30])
        self.assertIn("wikidata", ids_of(gladiator))

    def test_a_run_that_waits_still_gives_up_on_a_service_that_stays_busy(self):
        film(98)
        busy = [WikidataBusy(1)] * (wikidata_ids.MAX_WAITS + 1)
        waited = []

        report = sweep(connector=FakeConnector(raises=busy), wait=waited.append)

        self.assertEqual(len(waited), wikidata_ids.MAX_WAITS)
        self.assertTrue(report.stopped)

    def test_a_failed_batch_is_put_off_a_day_and_marked_as_nothing(self):
        # Asked again at the head of every run, a batch the service always fails
        # on would stand in front of every other title for good.
        gladiator = film(98)

        report = sweep(connector=FakeConnector(raises=[WikidataError("down")]))

        gladiator.refresh_from_db()
        self.assertFalse(gladiator.external_ids.exists())
        self.assertAlmostEqual(
            gladiator.wikidata_due_at,
            timezone.now() + wikidata_ids.FAILED_BACKOFF,
            delta=timedelta(minutes=1),
        )
        self.assertEqual((report.stopped, report.failed), ("down", 1))

    def test_the_run_goes_on_past_a_failed_batch(self):
        for number in range(1, BATCH + 2):
            film(number)
        connector = FakeConnector({MOVIE: {BATCH + 1: [GLADIATOR]}}, raises=[WikidataError("x")])

        sweep(connector=connector)

        self.assertEqual([len(numbers) for _kind, numbers in connector.asked], [BATCH, 1])
        self.assertIn("wikidata", ids_of(Movie.objects.get(tmdb_id=BATCH + 1)))

    def test_several_failures_in_a_row_are_an_outage_and_end_the_run(self):
        for number in range(1, BATCH * 4):
            film(number)
        down = [WikidataError("down")] * 10
        connector = FakeConnector(raises=down)

        sweep(connector=connector)

        self.assertEqual(len(connector.asked), wikidata_ids.MAX_FAILURES)

    def test_titles_go_fifty_to_a_query(self):
        for number in range(1, BATCH + 2):
            film(number)
        connector = FakeConnector()

        sweep(connector=connector)

        self.assertEqual([len(numbers) for _kind, numbers in connector.asked], [BATCH, 1])

    def test_a_limit_is_a_number_of_titles_of_each_kind(self):
        for number in (1, 2):
            film(number)
            TvShow.objects.create(tmdb_id=number)
        connector = FakeConnector()

        sweep(limit=1, connector=connector)

        self.assertEqual(connector.asked, [(MOVIE, [1]), (TV, [1])])

    def test_a_dry_run_reports_and_writes_nothing(self):
        gladiator = film(98)

        report = sweep(dry_run=True, connector=FakeConnector({MOVIE: {98: [GLADIATOR]}}))

        gladiator.refresh_from_db()
        self.assertTrue(is_due(gladiator))
        self.assertFalse(gladiator.external_ids.exists())
        self.assertEqual(gladiator.imdb_id, "")
        self.assertEqual(report.titles, 1)

    def test_the_nightly_task_and_the_command_run_the_same_sweep(self):
        film(98)
        connector = FakeConnector({MOVIE: {98: [GLADIATOR]}})
        out = StringIO()

        with patch.object(wikidata_ids, "WikidataConnector", return_value=connector):
            call_command("backfill_wikidata_ids", "--dry-run", stdout=out)
            result = tasks.sweep_wikidata_ids(limit=10)

        self.assertIn("would be: 1 titles", out.getvalue())
        self.assertEqual(result["titles"], 1)
        self.assertEqual(TvExternalId.objects.count(), 0)
        self.assertEqual(Movie.objects.get().external_ids.count(), 12)


class NamingTests(TestCase):
    @override_settings(WIKIDATA_CONTACT="ops@example.com")
    def test_the_operators_contact_is_given_when_there_is_one(self):
        self.assertRegex(
            wikidata_ids.user_agent(), r"^MovieBuff/\S+ \(ops@example\.com\) python-requests/\S+$"
        )

    @override_settings(WIKIDATA_CONTACT="", ACTIVITYPUB_DOMAIN="https://example.com")
    def test_the_servers_address_otherwise(self):
        self.assertIn("(https://example.com)", wikidata_ids.user_agent())


class SoonAfterAReadTests(TestCase):
    """A title the catalogue has just read is looked up a minute later, in a batch."""

    def setUp(self):
        self.queued = patch.object(tasks.sweep_wikidata_ids, "apply_async").start()
        self.addCleanup(patch.stopall)

    def test_reading_a_due_title_queues_one_short_run_however_many_are_read(self):
        with self.captureOnCommitCallbacks(execute=True):
            movie_read.send(sender=Movie, movie=film(98), payload={})
            show_read.send(sender=TvShow, show=TvShow.objects.create(tmdb_id=1), payload={})

        self.queued.assert_called_once_with(kwargs={"limit": BATCH}, countdown=60)

    def test_reading_a_title_not_due_queues_nothing(self):
        answered = film(98, wikidata_due_at=timezone.now() + RECHECK_AFTER)

        with self.captureOnCommitCallbacks(execute=True):
            movie_read.send(sender=Movie, movie=answered, payload={})

        self.queued.assert_not_called()
