"""The pages an import is driven from: ownership, and ticks read from the form, never from
absence.
"""

import io
import zipfile
from unittest.mock import patch

import requests
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from imports.models import ImportItem, ImportJob
from imports.sources import MOVIE, Entry, Extras, Part, Source, sources
from movies.models import Movie
from tv.models import TvShow

LETTERBOXD = reverse("bring_from", args=["letterboxd"])

DIARY_CSV = (
    "Date,Name,Year,Letterboxd URI,Rating,Rewatch,Tags,Watched Date\n"
    "2023-11-02,Parasite,2019,https://boxd.it/a,4,,,2019-12-01\n"
)


def an_export(**files):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        for name, body in files.items():
            zf.writestr(name, body)
    buffer.seek(0)
    buffer.name = "letterboxd.zip"
    return buffer


class UploadTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("member", password="secret")

    def setUp(self):
        self.client.force_login(self.user)

    def post(self, headers=None, **overrides):
        data = {"source": "letterboxd", "export": an_export(**{"diary.csv": DIARY_CSV})}
        data.update(overrides)
        with patch("imports.views.tasks.queue_scan") as queued:
            response = self.client.post(reverse("import_start"), data, headers=headers)
        return response, queued

    def test_a_file_becomes_a_job_and_is_sent_off_to_be_looked_up(self):
        # A member who chose no language reads the one their browser asks for, and
        # what the lookup writes is read on those same pages.
        response, queued = self.post(headers={"Accept-Language": "fr"})

        job = ImportJob.objects.get(user=self.user)
        self.assertRedirects(response, reverse("import_review", args=[job.pk]))
        self.assertEqual(job.items.count(), 1)
        queued.assert_called_once_with(job, "fr")

    def test_the_wrong_file_says_so_and_files_nothing(self):
        wrong = io.BytesIO(b"Name,Year\nHeat,1995")
        wrong.name = "ratings.csv"

        response, queued = self.post(export=wrong)

        self.assertRedirects(response, LETTERBOXD)
        self.assertFalse(ImportJob.objects.exists())
        queued.assert_not_called()

    def test_a_second_import_waits_for_the_first(self):
        self.post()

        response, queued = self.post()

        self.assertEqual(ImportJob.objects.count(), 1)
        self.assertRedirects(response, LETTERBOXD)
        queued.assert_not_called()

    def test_a_stranger_cannot_upload(self):
        self.client.logout()

        response = self.client.post(reverse("import_start"), {"source": "letterboxd"})

        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("login"), response.url)


def a_file(name, body=b"x"):
    found = io.BytesIO(body)
    found.name = name
    return found


class PartedUploadTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("member", password="secret")

    def setUp(self):
        self.client.force_login(self.user)
        self.handed = []
        parted = Source(
            key="letterboxd",
            label="Letterboxd",
            hint="",
            accepts=".csv",
            read=self.read,
            parts=(Part("ratings", "Ratings"), Part("lists", "Lists", many=True)),
        )
        builders = patch.dict("imports.sources._BUILDERS", {"letterboxd": lambda: parted})
        builders.start()
        self.addCleanup(builders.stop)

    def read(self, upload):
        self.handed.append(
            {key: [chosen.name for chosen in files] for key, files in upload.items()}
        )
        return [Entry(source_ref="heat", kind=MOVIE, title="Heat", year=1995, shelf="watched")]

    def post(self, data):
        with patch("imports.views.tasks.queue_scan"):
            return self.client.post(reverse("import_start"), {"source": "letterboxd", **data})

    def test_each_kind_reaches_the_reader_under_its_own_name(self):
        self.post(
            {
                "export_ratings": [a_file("a.csv"), a_file("b.csv")],
                "export_lists": [a_file("l1.csv"), a_file("l2.csv")],
            }
        )

        job = ImportJob.objects.get(user=self.user)
        self.assertEqual(self.handed[0], {"ratings": ["a.csv"], "lists": ["l1.csv", "l2.csv"]})
        self.assertEqual(job.filename, "a.csv, l1.csv, l2.csv")

    def test_a_kind_left_empty_is_handed_over_empty(self):
        self.post({"export_lists": [a_file("l1.csv")]})

        self.assertEqual(self.handed[0], {"ratings": [], "lists": ["l1.csv"]})

    def test_no_file_at_all_is_refused_and_files_nothing(self):
        response = self.post({})

        self.assertRedirects(response, LETTERBOXD)
        self.assertEqual(self.handed, [])
        self.assertFalse(ImportJob.objects.exists())

    def test_every_file_counts_towards_the_limit(self):
        with patch("imports.forms.MAX_UPLOAD_BYTES", 3):
            self.post(
                {
                    "export_ratings": [a_file("a.csv", b"xx")],
                    "export_lists": [a_file("l.csv", b"xx")],
                }
            )

        self.assertFalse(ImportJob.objects.exists())

    def test_the_page_draws_one_field_per_kind(self):
        page = self.client.get(LETTERBOXD)

        self.assertContains(page, 'name="export_ratings"')
        self.assertContains(page, 'name="export_lists"')
        self.assertContains(page, "multiple", count=1)
        self.assertNotContains(page, 'name="export"')


class LeftOutTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("member", password="secret")

    def setUp(self):
        self.client.force_login(self.user)
        counting = Source(
            key="letterboxd",
            label="Letterboxd",
            hint="",
            accepts=".zip",
            read=lambda _file: [Entry(source_ref="heat", kind=MOVIE, title="Heat")],
            read_extras=lambda _file: Extras(left_out={"emotions": 3, "moods": 2}),
            left_out_words={"emotions": lambda count: f"{count} emotions left out."},
        )
        builders = patch.dict("imports.sources._BUILDERS", {"letterboxd": lambda: counting})
        builders.start()
        self.addCleanup(builders.stop)

    def test_the_count_is_kept_and_only_what_the_source_words_is_said(self):
        with patch("imports.views.tasks.queue_scan"):
            self.client.post(
                reverse("import_start"), {"source": "letterboxd", "export": an_export()}
            )
        job = ImportJob.objects.get(user=self.user)

        page = self.client.get(reverse("import_review", args=[job.pk]))

        self.assertEqual(job.left_out, {"emotions": 3, "moods": 2})
        self.assertContains(page, "3 emotions left out.")
        self.assertNotContains(page, "moods")


class OwnershipTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = get_user_model().objects.create_user("owner", password="x")
        cls.other = get_user_model().objects.create_user("other", password="x")
        cls.job = ImportJob.objects.create(user=cls.owner, source="letterboxd", total=1)
        cls.item = ImportItem.objects.create(
            job=cls.job, source_ref="a", kind="movie", title="Parasite"
        )

    def setUp(self):
        self.client.force_login(self.other)

    def test_somebody_elses_import_cannot_be_read(self):
        response = self.client.get(reverse("import_review", args=[self.job.pk]))

        self.assertEqual(response.status_code, 404)

    def test_somebody_elses_import_cannot_be_applied(self):
        response = self.client.post(reverse("import_confirm", args=[self.job.pk]))

        self.assertEqual(response.status_code, 404)

    def test_somebody_elses_row_cannot_be_corrected(self):
        response = self.client.get(reverse("import_find", args=[self.item.pk]))

        self.assertEqual(response.status_code, 404)

    def test_somebody_elses_import_cannot_be_discarded(self):
        response = self.client.post(reverse("import_discard", args=[self.job.pk]))

        self.assertEqual(response.status_code, 404)
        self.assertTrue(ImportJob.objects.filter(pk=self.job.pk).exists())


class ReviewTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("member", password="x")
        cls.job = ImportJob.objects.create(
            user=cls.user, source="letterboxd", state=ImportJob.REVIEW, total=2
        )
        cls.movie = Movie.objects.create(
            tmdb_id=1, title="Parasite", overview="", tmdb_poster_path=""
        )
        cls.show = TvShow.objects.create(tmdb_id=2, title="Jujutsu Kaisen")
        cls.sure = ImportItem.objects.create(
            job=cls.job,
            source_ref="a",
            kind="movie",
            title="Parasite",
            movie=cls.movie,
            shelf="watched",
            state=ImportItem.MATCHED,
            selected=True,
        )
        cls.doubtful = ImportItem.objects.create(
            job=cls.job,
            source_ref="b",
            kind="tv",
            title="Jujutsu Kaisen",
            show=cls.show,
            shelf="watched",
            state=ImportItem.DOUBTFUL,
            note="No exact match; this is the closest.",
        )

    def setUp(self):
        self.client.force_login(self.user)

    def test_an_export_its_source_did_not_finish_is_said_to_be_partial(self):
        said = "did not finish this export"
        self.assertNotContains(self.client.get(reverse("import_review", args=[self.job.pk])), said)

        ImportJob.objects.filter(pk=self.job.pk).update(partial=True)

        self.assertContains(self.client.get(reverse("import_review", args=[self.job.pk])), said)

    def test_a_row_says_when_its_review_is_longer_than_an_import_keeps(self):
        said = "Review over 10,000 characters: the rest is left out."
        ImportItem.objects.filter(pk=self.sure.pk).update(review="w" * 10_000)
        self.assertNotContains(self.client.get(reverse("import_review", args=[self.job.pk])), said)

        ImportItem.objects.filter(pk=self.sure.pk).update(review="w" * 10_001)

        self.assertContains(self.client.get(reverse("import_review", args=[self.job.pk])), said)

    def test_the_page_puts_what_needs_a_decision_first(self):
        response = self.client.get(reverse("import_review", args=[self.job.pk]))

        self.assertContains(response, "Check these first")
        self.assertContains(response, "Ready to import")
        self.assertContains(response, "No exact match")

    def test_a_row_shows_what_the_export_said_and_what_was_found_for_it(self):
        wrong = ImportItem.objects.create(
            job=self.job,
            source_ref="d",
            kind="movie",
            title="A Very Different Film",
            year=2019,
            movie=Movie.objects.create(
                tmdb_id=9, title="Mother of Chernobyl", overview="", tmdb_poster_path="/m.jpg"
            ),
            shelf="watched",
            state=ImportItem.DOUBTFUL,
            note="No exact match; this is the closest.",
        )

        response = self.client.get(reverse("import_review", args=[self.job.pk]))

        self.assertContains(response, "A Very Different Film")
        self.assertContains(response, "Mother of Chernobyl")
        self.assertContains(response, "Found on MovieBuff")
        # Opened beside the list, so the ticks not yet sent are not lost.
        self.assertContains(
            response,
            f'href="{wrong.movie.get_absolute_url()}" target="_blank" rel="noopener noreferrer"',
        )
        self.assertContains(response, "/w92/m.jpg")
        self.assertEqual(wrong.selected, False)

    def test_a_row_opens_the_title_on_its_service_in_a_new_tab_beside_its_tick(self):
        ImportItem.objects.filter(pk=self.sure.pk).update(link="https://boxd.it/2a1i")

        response = self.client.get(reverse("import_review", args=[self.job.pk]))

        page = response.content.decode()
        link = page.index('href="https://boxd.it/2a1i"')
        self.assertIn('target="_blank" rel="noopener noreferrer"', page[link : link + 80])
        self.assertContains(response, 'aria-label="Open on Letterboxd, in a new tab"')
        # Outside the tick's label: a click on the link must not also tick or untick the row.
        label = page.index(f'for="keep-{self.sure.pk}"')
        self.assertLess(page.index("</label>", label), link)
        self.assertEqual(page.count("import-source-link"), 1)

    def test_a_sure_row_arrives_ticked_and_a_doubtful_one_does_not(self):
        response = self.client.get(reverse("import_review", args=[self.job.pk]))

        page = response.content.decode()
        self.assertIn(f'value="{self.sure.pk}"', page)
        sure = page.split(f'value="{self.sure.pk}"')[1][:40]
        doubtful = page.split(f'value="{self.doubtful.pk}"')[1][:40]
        self.assertIn("checked", sure)
        self.assertNotIn("checked", doubtful)

    def test_confirming_keeps_what_was_ticked(self):
        with patch("imports.views.tasks.queue_apply") as queued:
            self.client.post(
                reverse("import_confirm", args=[self.job.pk]),
                {"keep": [str(self.doubtful.pk)]},
            )

        self.sure.refresh_from_db()
        self.doubtful.refresh_from_db()
        # An unticked box sends nothing: reading absence would make a row impossible to untick.
        self.assertFalse(self.sure.selected)
        self.assertTrue(self.doubtful.selected)
        queued.assert_called_once()

    def test_confirming_a_review_of_thousands_of_titles_is_not_refused(self):
        ticked = [str(self.sure.pk)] + [str(pk) for pk in range(10**6, 10**6 + 5000)]

        with patch("imports.views.tasks.queue_apply") as queued:
            response = self.client.post(
                reverse("import_confirm", args=[self.job.pk]), {"keep": ticked}
            )

        self.assertRedirects(response, reverse("import_review", args=[self.job.pk]))
        self.sure.refresh_from_db()
        self.assertTrue(self.sure.selected)
        queued.assert_called_once()

    def test_confirming_nothing_says_so_rather_than_running_an_empty_import(self):
        with patch("imports.views.tasks.queue_apply") as queued:
            response = self.client.post(reverse("import_confirm", args=[self.job.pk]), {})

        self.assertRedirects(response, reverse("import_review", args=[self.job.pk]))
        queued.assert_not_called()

    def test_a_row_nothing_was_found_for_cannot_be_ticked_into_existence(self):
        nothing = ImportItem.objects.create(
            job=self.job,
            source_ref="c",
            kind="movie",
            title="Zzz",
            state=ImportItem.UNMATCHED,
        )

        with patch("imports.views.tasks.queue_apply"):
            self.client.post(
                reverse("import_confirm", args=[self.job.pk]),
                {"keep": [str(nothing.pk), str(self.sure.pk)]},
            )

        nothing.refresh_from_db()
        self.assertFalse(nothing.selected)

    def test_a_finished_import_still_shows_what_it_wrote_and_what_was_there(self):
        ImportJob.objects.filter(pk=self.job.pk).update(state=ImportJob.DONE)
        ImportItem.objects.filter(pk=self.sure.pk).update(state=ImportItem.APPLIED)
        ImportItem.objects.filter(pk=self.doubtful.pk).update(state=ImportItem.UNCHANGED)

        response = self.client.get(reverse("import_review", args=[self.job.pk]))

        self.assertContains(response, "Letterboxd: done")
        self.assertContains(response, "1 added")
        self.assertContains(response, "1 already there")
        self.assertContains(response, "Parasite")
        self.assertContains(response, "Jujutsu Kaisen")
        self.assertNotContains(response, 'name="keep"')

    def test_the_review_and_its_search_sit_under_their_service(self):
        review = self.client.get(reverse("import_review", args=[self.job.pk]))
        find = self.client.get(reverse("import_find", args=[self.doubtful.pk]), {"q": ""})

        for page in (review, find):
            self.assertContains(page, f'href="{LETTERBOXD}"')
            self.assertContains(page, f"{reverse('settings')}?tab=import")
        self.assertContains(find, reverse("import_review", args=[self.job.pk]))

    def test_discarding_takes_the_proposal_away(self):
        response = self.client.post(reverse("import_discard", args=[self.job.pk]))

        self.assertRedirects(response, LETTERBOXD)
        self.assertFalse(ImportJob.objects.filter(pk=self.job.pk).exists())


class FindTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("member", password="x")
        cls.job = ImportJob.objects.create(
            user=cls.user, source="letterboxd", state=ImportJob.REVIEW, total=1
        )
        cls.item = ImportItem.objects.create(
            job=cls.job,
            source_ref="a",
            kind="movie",
            title="Heat",
            state=ImportItem.UNMATCHED,
            note="Nothing answers to this title.",
        )

    def setUp(self):
        self.client.force_login(self.user)

    def test_the_search_offers_what_tmdb_has(self):
        with patch("imports.services.TMDbConnector") as connector_cls:
            connector_cls.return_value.search_movie.return_value = [
                {"id": 949, "title": "Heat", "release_date": "1995-12-15", "overview": "Cops."}
            ]
            response = self.client.get(reverse("import_find", args=[self.item.pk]))

        self.assertContains(response, "Heat")
        self.assertContains(response, "1995")

    def test_each_title_offered_opens_its_page_here_in_a_new_tab(self):
        with patch("imports.services.TMDbConnector") as connector_cls:
            connector_cls.return_value.search_movie.return_value = [
                {"id": 949, "title": "Heat", "release_date": "1995-12-15"},
                {"title": "Heat Without A Number"},
                {"id": "949; drop", "title": "Heat With A Strange Number"},
            ]
            connector_cls.return_value.search_tv.return_value = [
                {"id": 87108, "name": "Heat Wave", "first_air_date": "2019-05-06"}
            ]
            response = self.client.get(reverse("import_find", args=[self.item.pk]))

        for page in (
            reverse("handle_movie_redirect", args=[949]),
            reverse("tv_tmdb_redirect", args=[87108]),
        ):
            self.assertContains(
                response, f'href="{page}" target="_blank" rel="noopener noreferrer"'
            )
        self.assertContains(response, ", in a new tab</span>", count=2)
        self.assertNotContains(response, "Heat Without A Number")
        self.assertNotContains(response, "Heat With A Strange Number")

    def test_the_title_searched_for_opens_on_its_service_in_a_new_tab(self):
        self.item.link = "https://boxd.it/2a1i"
        self.item.save(update_fields=["link"])

        with patch("imports.services.TMDbConnector") as connector_cls:
            connector_cls.return_value.search_movie.return_value = []
            response = self.client.get(reverse("import_find", args=[self.item.pk]))

        self.assertContains(response, 'href="https://boxd.it/2a1i" target="_blank"')
        self.assertContains(response, 'aria-label="Open on Letterboxd, in a new tab"')

    @patch("connectors.tmdb_connector.tmdb")
    def test_titles_tmdb_flags_adult_are_never_offered(self, tmdb):
        tmdb.Search.return_value.results = [
            {"id": 1, "title": "Heat Pornographic", "release_date": "1995-01-01", "adult": True},
            {"id": 949, "title": "Heat", "release_date": "1995-12-15", "adult": False},
        ]

        response = self.client.get(reverse("import_find", args=[self.item.pk]))

        self.assertContains(response, 'name="tmdb_id" value="949"')
        self.assertNotContains(response, "Heat Pornographic")
        self.assertIs(tmdb.Search.return_value.movie.call_args.kwargs["include_adult"], True)

    def test_the_year_the_export_gave_narrows_the_first_search(self):
        # What the scan searched with: dropping it would hide the very title the scan found.
        self.item.year = 1995
        self.item.save(update_fields=["year"])

        with patch("imports.services.TMDbConnector") as connector_cls:
            connector_cls.return_value.search_movie.return_value = []
            self.client.get(reverse("import_find", args=[self.item.pk]))

        connector_cls.return_value.search_movie.assert_any_call("Heat", year=1995)

    def test_words_the_member_typed_are_theirs_and_carry_no_year(self):
        self.item.year = 1995
        self.item.save(update_fields=["year"])

        with patch("imports.services.TMDbConnector") as connector_cls:
            connector_cls.return_value.search_movie.return_value = []
            self.client.get(reverse("import_find", args=[self.item.pk]), {"q": "Heat and Dust"})

        connector_cls.return_value.search_movie.assert_any_call("Heat and Dust")

    def test_a_series_is_offered_for_a_row_the_export_called_a_film(self):
        with patch("imports.services.TMDbConnector") as connector_cls:
            connector_cls.return_value.search_movie.return_value = []
            connector_cls.return_value.search_tv.return_value = [
                {"id": 87108, "name": "Chernobyl", "first_air_date": "2019-05-06"}
            ]
            response = self.client.get(reverse("import_find", args=[self.item.pk]))

        self.assertContains(response, "Chernobyl")
        self.assertContains(response, 'name="kind" value="tv"')

    def test_the_way_back_and_out_sit_above_the_results_and_below_them(self):
        for label, found in (("results", [{"id": 949, "title": "Heat"}]), ("nothing", [])):
            with self.subTest(label), patch("imports.services.TMDbConnector") as connector_cls:
                connector_cls.return_value.search_movie.return_value = found
                connector_cls.return_value.search_tv.return_value = []
                response = self.client.get(reverse("import_find", args=[self.item.pk]))

                page = response.content.decode()
                self.assertEqual(page.count(reverse("import_skip", args=[self.item.pk])), 2)
                self.assertContains(response, "Back to the list", count=2)
                if found:
                    first_result = page.index('name="tmdb_id"')
                    self.assertLess(page.index("Leave this one out"), first_result)

    def test_with_no_words_to_search_the_way_back_and_out_is_shown_once(self):
        ImportItem.objects.filter(pk=self.item.pk).update(title="")

        response = self.client.get(reverse("import_find", args=[self.item.pk]))

        self.assertContains(response, reverse("import_skip", args=[self.item.pk]), count=1)

    def test_a_scroll_asking_for_more_gets_the_rows_and_not_the_page(self):
        with patch("imports.services.TMDbConnector") as connector_cls:
            connector_cls.return_value.search_movie.return_value = [
                {"id": n, "title": f"Heat {n}", "release_date": "1995-12-15"} for n in range(1, 15)
            ]
            response = self.client.get(
                reverse("import_find", args=[self.item.pk]),
                {"page": "2"},
                headers={"HX-Request": "true"},
            )

        self.assertNotContains(response, "<html")
        self.assertContains(response, "Heat 11")
        self.assertNotContains(response, reverse("import_skip", args=[self.item.pk]))

    def test_tmdb_being_out_is_an_empty_list_not_a_crash(self):
        with patch("imports.services.TMDbConnector") as connector_cls:
            connector_cls.return_value.search_movie.side_effect = requests.ConnectionError("down")
            response = self.client.get(reverse("import_find", args=[self.item.pk]))

        self.assertEqual(response.status_code, 200)

    def test_picking_a_result_catalogues_it_and_ticks_the_row(self):
        with patch("movies.services.TMDbConnector") as connector_cls:
            connector_cls.return_value.get_movie_details.return_value = {
                "id": 949,
                "title": "Heat",
                "overview": "Cops.",
                "release_date": "1995-12-15",
            }
            response = self.client.post(
                reverse("import_choose", args=[self.item.pk]), {"tmdb_id": "949"}
            )

        self.item.refresh_from_db()
        self.assertRedirects(response, reverse("import_review", args=[self.job.pk]))
        self.assertEqual(self.item.state, ImportItem.MATCHED)
        self.assertTrue(self.item.selected)
        self.assertEqual(self.item.movie.tmdb_id, 949)

    def test_picking_a_series_turns_the_row_into_one(self):
        with patch("tv.services.catalogue.TMDbConnector") as connector_cls:
            connector_cls.return_value.get_tv_details.return_value = {
                "id": 87108,
                "name": "Chernobyl",
                "overview": "",
                "first_air_date": "2019-05-06",
                "seasons": [],
                "external_ids": {},
            }
            response = self.client.post(
                reverse("import_choose", args=[self.item.pk]),
                {"tmdb_id": "87108", "kind": "tv"},
            )

        self.item.refresh_from_db()
        self.assertRedirects(response, reverse("import_review", args=[self.job.pk]))
        self.assertEqual(self.item.kind, "tv")
        self.assertEqual(self.item.show.tmdb_id, 87108)

    def test_something_that_is_not_a_title_is_refused(self):
        response = self.client.post(
            reverse("import_choose", args=[self.item.pk]), {"tmdb_id": "../../etc"}
        )

        self.assertRedirects(response, reverse("import_find", args=[self.item.pk]))
        self.item.refresh_from_db()
        self.assertIsNone(self.item.movie)

    def test_leaving_a_row_out_stops_the_list_asking(self):
        response = self.client.post(reverse("import_skip", args=[self.item.pk]))

        self.item.refresh_from_db()
        self.assertRedirects(response, reverse("import_review", args=[self.job.pk]))
        self.assertFalse(self.item.selected)


class SettingsPanelTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("member", password="x")

    def setUp(self):
        self.client.force_login(self.user)

    def test_the_tab_offers_every_service_and_each_page_says_where_the_file_is(self):
        response = self.client.get(f"{reverse('settings')}?tab=import")

        for service in {found.service_key for found in sources()}:
            self.assertContains(response, reverse("bring_from", args=[service]))
        for key, hint, export_url in (
            ("letterboxd", "Export your data", "https://letterboxd.com/settings/data/"),
            ("trakt", "Settings → Data → Export now", "https://app.trakt.tv/settings/data"),
        ):
            with self.subTest(key):
                page = self.client.get(reverse("bring_from", args=[key]))
                self.assertContains(page, f"img/services/{key}.svg")
                self.assertContains(page, hint)
                self.assertContains(page, export_url)
                self.assertContains(page, 'name="export"')
                self.assertContains(page, f'value="{key}"')

    def test_each_tile_says_what_came_of_the_last_import_and_the_tab_lists_them(self):
        ImportJob.objects.create(user=self.user, source="letterboxd", state=ImportJob.DONE)
        ImportJob.objects.create(user=self.user, source="mal", state=ImportJob.FAILED)

        response = self.client.get(f"{reverse('settings')}?tab=import")

        self.assertContains(response, "Imported on")
        self.assertContains(response, "The last import stopped")
        self.assertContains(response, "Imports you have run")

    def test_a_refused_file_says_why_on_its_service_page(self):
        too_big = io.BytesIO(b"x")
        too_big.name = "export.zip"

        with patch("imports.forms.MAX_UPLOAD_BYTES", 0):
            response = self.client.post(
                reverse("import_start"), {"source": "letterboxd", "export": too_big}, follow=True
            )

        self.assertRedirects(response, LETTERBOXD)
        self.assertContains(response, "larger than")
        self.assertFalse(ImportJob.objects.exists())

    def test_once_imported_a_page_says_when_and_folds_the_way_in(self):
        job = ImportJob.objects.create(user=self.user, source="letterboxd", state=ImportJob.DONE)

        page = self.client.get(LETTERBOXD)

        self.assertContains(page, "Imported on")
        self.assertContains(page, reverse("import_review", args=[job.pk]))
        self.assertContains(page, "Import again</summary>")
        self.assertContains(page, 'name="export"')

    def test_a_service_nothing_answers_to_has_no_page(self):
        self.assertEqual(self.client.get(reverse("bring_from", args=["simkl"])).status_code, 404)

    def test_an_import_already_going_is_offered_instead_of_a_second_one(self):
        job = ImportJob.objects.create(
            user=self.user, source="letterboxd", state=ImportJob.REVIEW, total=3
        )

        response = self.client.get(f"{reverse('settings')}?tab=import")
        page = self.client.get(LETTERBOXD)

        self.assertContains(response, reverse("import_review", args=[job.pk]))
        self.assertContains(page, reverse("import_review", args=[job.pk]))
        self.assertNotContains(page, 'name="export"')
