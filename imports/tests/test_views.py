"""The pages an import is driven from: ownership, and ticks read from the form, never from
absence.
"""

import datetime
import io
import zipfile
from unittest.mock import patch

import requests
from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from imports import decisions
from imports.models import STALLED_AFTER, ImportItem, ImportJob
from imports.sources import MOVIE, Entry, Extras, Part, Source, sources
from movies.models import Movie, Watched
from recap.models import Recap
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

    def test_the_wrong_file_says_so_files_nothing_and_is_logged_without_its_name(self):
        wrong = io.BytesIO(b"Name,Year\nHeat,1995")
        wrong.name = "letterboxd-someone-ratings.CSV"

        with self.assertLogs("imports.views", "WARNING") as logged:
            response, queued = self.post(export=wrong)

        self.assertContains(response, "not a Letterboxd export", status_code=400)
        self.assertFalse(ImportJob.objects.exists())
        queued.assert_not_called()
        [line] = logged.output
        self.assertIn("source=letterboxd files=1 kinds=.csv bytes=19", line)
        self.assertIn("not a Letterboxd export", line)
        self.assertNotIn("someone", line)

    def test_the_address_opened_again_leads_back_to_the_imports(self):
        response = self.client.get(reverse("import_start"))

        self.assertRedirects(response, f"{reverse('settings')}?tab=import")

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
        with self.assertLogs("imports.views", "WARNING") as logged:
            response = self.post({})

        self.assertIn("files=0 kinds= bytes=0", logged.output[0])
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.handed, [])
        self.assertFalse(ImportJob.objects.exists())

    def test_every_file_counts_towards_the_limit(self):
        with (
            patch("imports.forms.MAX_UPLOAD_BYTES", 3),
            self.assertLogs("imports.views", "WARNING") as logged,
        ):
            self.post(
                {
                    "export_ratings": [a_file("a.csv", b"xx")],
                    "export_lists": [a_file("export-john.smith-2026", b"xx")],
                }
            )

        self.assertFalse(ImportJob.objects.exists())
        self.assertIn("files=2 kinds=.csv,other bytes=4", logged.output[0])
        self.assertNotIn("smith", logged.output[0])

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

    def test_a_failed_import_is_not_started_again_while_another_is_open(self):
        failed = ImportJob.objects.create(user=self.user, source="trakt", state=ImportJob.FAILED)

        with patch("imports.tasks.scan_import.delay") as delay:
            response = self.client.post(reverse("import_resume", args=[failed.pk]), follow=True)

        delay.assert_not_called()
        self.assertContains(response, "Finish or discard the import you already have")

    def test_an_import_still_moving_is_not_started_twice(self):
        for state in (ImportJob.SCANNING, ImportJob.APPLYING):
            with self.subTest(state=state):
                ImportJob.objects.filter(pk=self.job.pk).update(
                    state=state, updated_at=timezone.now()
                )

                with (
                    patch("imports.tasks.scan_import.delay") as scanned,
                    patch("imports.tasks.apply_import.delay") as applied,
                ):
                    page = self.client.get(reverse("import_review", args=[self.job.pk]))
                    self.client.post(reverse("import_resume", args=[self.job.pk]))

                self.assertNotContains(page, "start it again")
                scanned.assert_not_called()
                applied.assert_not_called()

                # Stalled: the worker died or lost it. Both steps skip what is settled.
                ImportJob.objects.filter(pk=self.job.pk).update(
                    updated_at=timezone.now() - STALLED_AFTER
                )
                step = "scan" if state == ImportJob.SCANNING else "apply"
                with patch(f"imports.tasks.{step}_import.delay") as sent:
                    page = self.client.get(reverse("import_review", args=[self.job.pk]))
                    self.client.post(reverse("import_resume", args=[self.job.pk]))

                self.assertContains(page, "start it again")
                sent.assert_called_once()

    def test_the_page_puts_what_needs_a_decision_first(self):
        response = self.client.get(reverse("import_review", args=[self.job.pk]))

        self.assertContains(response, "To check")
        self.assertContains(response, "Ready to import")
        self.assertContains(response, "No exact match")
        self.assertContains(response, '<a href="#import-ready">1 ready</a>', html=True)
        self.assertContains(response, '<a href="#import-doubtful">1 to check</a>', html=True)
        self.assertContains(response, "Import 1 title<")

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

    def test_confirming_nothing_new_says_so_rather_than_running_an_empty_import(self):
        written = ImportItem.objects.create(
            job=self.job,
            source_ref="w",
            kind="movie",
            title="Heat",
            movie=self.movie,
            state=ImportItem.APPLIED,
            selected=True,
        )
        for ticked in ([], [written.pk]):
            with self.subTest(ticked=ticked), patch("imports.views.tasks.queue_apply") as queued:
                response = self.client.post(
                    reverse("import_confirm", args=[self.job.pk]), {"keep": ticked}
                )

                self.assertRedirects(response, reverse("import_review", args=[self.job.pk]))
                queued.assert_not_called()

    def test_a_form_sent_twice_writes_once(self):
        confirm = reverse("import_confirm", args=[self.job.pk])
        with patch("imports.views.tasks.queue_apply") as queued:
            self.client.post(confirm, {"keep": [str(self.sure.pk)]})
            response = self.client.post(confirm, {"keep": [str(self.sure.pk)]}, follow=True)

        queued.assert_called_once()
        self.assertContains(response, "This import is still running.")

    def test_ticks_are_kept_as_they_change_and_by_each_button_leaving_the_page(self):
        ticks = reverse("import_ticks", args=[self.job.pk])
        ticked = {"keep": [str(self.doubtful.pk)]}

        quiet = self.client.post(
            ticks,
            {"keep": [str(self.doubtful.pk), str(self.sure.pk)]},
            headers={"HX-Request": "true"},
        )
        self.assertContains(quiet, "Import 2 titles")
        self.assertContains(quiet, 'hx-swap-oob="true"')
        quiet = self.client.post(ticks, ticked, headers={"HX-Request": "true"})
        self.assertContains(quiet, "Import 1 title<")
        self.doubtful.refresh_from_db()
        self.sure.refresh_from_db()
        self.assertEqual((self.doubtful.selected, self.sure.selected), (True, False))
        # Digits Python cannot read as a number are ignored, never a crash.
        self.assertEqual(self.client.post(ticks, {"keep": ["²"], "find": "²"}).status_code, 302)

        for button, landing in (
            ({"find": self.doubtful.pk}, reverse("import_find", args=[self.doubtful.pk])),
            ({"away": "1"}, f"{reverse('settings')}?tab=import"),
        ):
            with self.subTest(button=button):
                ImportItem.objects.filter(pk=self.doubtful.pk).update(selected=False)
                response = self.client.post(ticks, {**ticked, **button})

                self.assertRedirects(response, landing, fetch_redirect_response=False)
                self.doubtful.refresh_from_db()
                self.assertTrue(self.doubtful.selected)

    def test_a_tick_from_a_page_left_behind_reloads_it_to_say_why(self):
        ImportJob.objects.filter(pk=self.job.pk).update(state=ImportJob.APPLYING)

        response = self.client.post(
            reverse("import_ticks", args=[self.job.pk]), {}, headers={"HX-Request": "true"}
        )

        self.assertEqual(response.headers.get("HX-Refresh"), "true")
        page = self.client.get(reverse("import_review", args=[self.job.pk]))
        self.assertContains(page, "This import is still running.")

    def test_the_page_says_where_an_import_stands_and_finishing_leaves_the_rest_as_found(self):
        ImportItem.objects.filter(pk=self.sure.pk).update(state=ImportItem.APPLIED)
        review = reverse("import_review", args=[self.job.pk])
        page = self.client.get(review)
        self.assertContains(
            page, '1 imported · <a href="#import-doubtful">1 to check</a>', html=True
        )
        self.assertContains(page, reverse("import_finish", args=[self.job.pk]), count=2)
        self.assertNotContains(page, reverse("import_discard", args=[self.job.pk]))

        response = self.client.post(reverse("import_finish", args=[self.job.pk]), follow=True)

        self.job.refresh_from_db()
        self.assertEqual(self.job.state, ImportJob.DONE)
        self.assertContains(response, "1 not imported")
        self.assertNotContains(response, 'name="keep"')
        # Not left out, which only the member does, so the next import looks it up afresh; and a
        # finished import takes no more decisions.
        self.client.post(
            reverse("import_ticks", args=[self.job.pk]), {"leave_out": self.doubtful.pk}
        )
        decisions.keep_ticked(self.job, {self.doubtful.pk})
        self.doubtful.refresh_from_db()
        self.assertEqual(
            (self.doubtful.state, self.doubtful.selected), (ImportItem.DOUBTFUL, False)
        )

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

        ImportItem.objects.filter(pk=self.sure.pk).update(state=ImportItem.UNCHANGED)
        nothing_new = self.client.get(reverse("import_review", args=[self.job.pk]))
        self.assertContains(nothing_new, "2 were already there")
        self.assertContains(response, "1 was already there and was left as it is.")
        self.assertNotContains(nothing_new, "added to your account")
        self.assertNotContains(nothing_new, "Nothing was imported")

    def test_a_finished_import_tells_of_last_year_while_its_recap_waits(self):
        ImportJob.objects.filter(pk=self.job.pk).update(state=ImportJob.DONE)
        ImportItem.objects.filter(pk=self.sure.pk).update(state=ImportItem.APPLIED)
        year = timezone.localdate().year
        for seen_in in (year - 1, year):
            for n in range(5):
                Watched.objects.create(
                    user=self.user,
                    movie=Movie.objects.create(title=f"Seen {seen_in} {n}"),
                    watched_date=timezone.make_aware(datetime.datetime(seen_in, 3, 1, 20)),
                )
        ready = f"Your {year - 1} in movies and series is ready."
        review = reverse("import_review", args=[self.job.pk])
        # While a recap can be made, the banner of every page says it once; the import's end does
        # not repeat it.
        for month, told, link in (
            (6, year - 1, f"?tab=year&amp;year={year - 1}"),
            (1, year - 1, 'id="recap-banner"'),
            (12, year, 'id="recap-banner"'),
        ):
            with (
                self.subTest(month=month),
                patch(
                    "django.utils.timezone.localdate", return_value=datetime.date(year, month, 15)
                ),
            ):
                page = self.client.get(review)
                self.assertContains(page, f"Your {told} in movies and series is ready.", count=1)
                self.assertContains(page, link)
        Recap.objects.create(
            user=self.user, year=year - 1, key="k", facts={}, made_at=timezone.now()
        )
        with patch("django.utils.timezone.localdate", return_value=datetime.date(year, 6, 15)):
            self.assertNotContains(self.client.get(review), ready)

    def test_the_review_and_its_search_sit_under_their_service(self):
        review = self.client.get(reverse("import_review", args=[self.job.pk]))
        find = self.client.get(reverse("import_find", args=[self.doubtful.pk]), {"q": ""})

        for page in (review, find):
            self.assertContains(page, f'href="{LETTERBOXD}"')
            self.assertContains(page, f"{reverse('settings')}?tab=import")
        self.assertContains(find, reverse("import_review", args=[self.job.pk]))

    def test_discarding_takes_the_proposal_away_until_part_of_it_is_written(self):
        ImportItem.objects.filter(pk=self.sure.pk).update(state=ImportItem.APPLIED)
        self.client.post(reverse("import_discard", args=[self.job.pk]))
        self.assertTrue(ImportJob.objects.filter(pk=self.job.pk).exists())
        ImportItem.objects.filter(pk=self.sure.pk).update(state=ImportItem.MATCHED)
        # Nor while its first part is being written, from a page left open.
        ImportJob.objects.filter(pk=self.job.pk).update(state=ImportJob.APPLYING)
        self.client.post(reverse("import_discard", args=[self.job.pk]))
        self.assertTrue(ImportJob.objects.filter(pk=self.job.pk).exists())
        ImportJob.objects.filter(pk=self.job.pk).update(state=ImportJob.REVIEW)

        response = self.client.post(reverse("import_discard", args=[self.job.pk]))

        self.assertRedirects(response, LETTERBOXD)
        self.assertFalse(ImportJob.objects.filter(pk=self.job.pk).exists())


class ReviewPagesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("member", password="x")
        cls.job = ImportJob.objects.create(
            user=cls.user, source="letterboxd", state=ImportJob.REVIEW, total=13
        )
        show = TvShow.objects.create(tmdb_id=2, title="Jujutsu Kaisen")

        def row(title, state, **fields):
            return ImportItem.objects.create(
                job=cls.job, source_ref=title, title=title, state=state, **fields
            )

        cls.films = [
            row(
                f"Film {n}",
                ImportItem.MATCHED,
                kind="movie",
                selected=True,
                movie=Movie.objects.create(tmdb_id=10 + n, title=f"Film {n}", tmdb_poster_path=""),
            )
            for n in range(5)
        ]
        cls.seasons = [
            row(f"Jujutsu Kaisen {n}", ImportItem.MATCHED, kind="tv", selected=True, show=show)
            for n in (1, 2)
        ]
        cls.doubts = [row(f"Doubt {n}", ImportItem.UNMATCHED, kind="movie") for n in range(3)]
        for n in range(3):
            row(f"Gone {n}", ImportItem.LEFT_OUT, kind="movie")

    def setUp(self):
        self.client.force_login(self.user)

    @patch("imports.selectors.REVIEW_PAGE", 2)
    # Outside the recap's window, whose banner reads more.
    @patch("recap.context_processors.banner", lambda user, today: None)
    def test_a_big_import_is_drawn_a_page_of_each_part_at_a_time(self):
        review = reverse("import_review", args=[self.job.pk])

        with self.assertNumQueries(21):
            page = self.client.get(review)

        # As many queries whatever the number of rows drawn, once the page's own reads are cached.
        for size in (2, 50):
            with (
                self.subTest(size=size),
                patch("imports.selectors.REVIEW_PAGE", size),
                self.assertNumQueries(16),
            ):
                self.client.get(review)

        self.assertContains(page, "7 titles were found beyond doubt")
        self.assertContains(page, "Film 1")
        self.assertNotContains(page, "Film 2")
        self.assertContains(page, f'hx-get="{review}?ready=2&amp;part=ready"')
        more = self.client.get(
            review, {"ready": 3, "part": "ready"}, headers={"HX-Request": "true"}
        )
        self.assertNotContains(more, "<html")
        self.assertNotContains(more, "Film 3")
        # A page holds a series whole, and names a kind only where it starts.
        for drawn in ("Film 4", "Jujutsu Kaisen 1", "Jujutsu Kaisen 2", ">Series<"):
            self.assertContains(more, drawn)
        self.assertNotContains(more, ">Movies<")
        # The form learns the page reached, to come back to it; past the end, nothing comes twice.
        self.assertContains(more, 'name="ready" value="3" id="import-at-ready" hx-swap-oob="true"')
        past = self.client.get(
            review, {"ready": 9, "part": "ready"}, headers={"HX-Request": "true"}
        )
        self.assertNotContains(past, "Film")
        # Drawn whole, a page keeps those above it, and its first row is where a reader lands.
        whole = self.client.get(review, {"ready": 2})
        self.assertContains(whole, "Film 0")
        self.assertContains(whole, "Film 3")
        self.assertNotContains(whole, "Film 4")
        row = whole.content.decode().index('id="import-ready-new"')
        self.assertIn("Film 2", whole.content.decode()[row : row + 2000])
        self.assertNotIn("Film 1", whole.content.decode()[row : row + 2000])
        # A later page of a folded part opens it.
        self.assertContains(self.client.get(review, {"set_aside": 2}), 'id="import-set_aside" open')

    def test_ticks_sent_from_one_page_leave_the_other_pages_alone(self):
        first, second, third, fourth = (film.pk for film in self.films[:4])
        # Unticked on the first page as it changes, then imported from the second, one unticked.
        self.client.post(
            reverse("import_ticks", args=[self.job.pk]),
            {"shown": ["", first, second], "keep": [second]},
            headers={"HX-Request": "true"},
        )
        with patch("imports.views.tasks.queue_apply"):
            self.client.post(
                reverse("import_confirm", args=[self.job.pk]),
                {"shown": ["", third, fourth], "keep": [fourth]},
            )

        ticked = set(self.job.items.filter(selected=True).values_list("pk", flat=True))
        self.assertEqual(
            ticked, {second, fourth, self.films[4].pk, *(season.pk for season in self.seasons)}
        )
        self.job.refresh_from_db()
        self.assertEqual(self.job.writing, len(ticked))

    def test_without_scripts_each_way_off_a_page_comes_back_to_it(self):
        ticks = reverse("import_ticks", args=[self.job.pk])
        review = reverse("import_review", args=[self.job.pk])
        at = {"doubtful": 2, "ready": 3, "shown": ""}
        doubt = self.doubts[0]

        for posted, landing in (
            ({"more": "ready"}, f"{review}?doubtful=2&ready=4#import-ready-new"),
            ({"find": doubt.pk}, f"{reverse('import_find', args=[doubt.pk])}?doubtful=2&ready=3"),
            ({"leave_out": doubt.pk}, f"{review}?doubtful=2&ready=3#import-doubtful"),
            ({"ready": "x", "more": "doubtful"}, f"{review}?doubtful=3#import-doubtful-new"),
        ):
            with self.subTest(posted=posted):
                response = self.client.post(ticks, {**at, **posted})

                self.assertRedirects(response, landing, fetch_redirect_response=False)

        with patch("imports.services.TMDbConnector") as connector_cls:
            connector_cls.return_value.search_movie.return_value = []
            connector_cls.return_value.search_tv.return_value = []
            found = self.client.get(reverse("import_find", args=[self.doubts[1].pk]), at)
        self.assertContains(found, f'href="{review}?doubtful=2&amp;ready=3"', count=3)
        skipped = self.client.post(reverse("import_skip", args=[self.doubts[1].pk]), at)
        self.assertRedirects(skipped, f"{review}?doubtful=2&ready=3", fetch_redirect_response=False)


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
        found = [
            {"id": 1, "title": "Heat Pornographic", "release_date": "1995-01-01", "adult": True},
            {"id": 949, "title": "Heat", "release_date": "1995-12-15", "adult": False},
        ]
        tmdb.Search.return_value.movie.return_value = {"results": found, "total_results": 2}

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
                reverse("import_choose", args=[self.item.pk]),
                {"tmdb_id": "949", "doubtful": 3},
            )

        self.item.refresh_from_db()
        # Back to the page of the review the search was opened from.
        self.assertRedirects(
            response,
            f"{reverse('import_review', args=[self.job.pk])}?doubtful=3",
            fetch_redirect_response=False,
        )
        self.assertEqual(self.item.state, ImportItem.MATCHED)
        self.assertTrue(self.item.selected)
        self.assertEqual(self.item.movie.tmdb_id, 949)

    def test_a_title_already_written_cannot_be_picked_again(self):
        ImportItem.objects.filter(pk=self.item.pk).update(state=ImportItem.APPLIED)
        other = ImportItem.objects.create(
            job=self.job, source_ref="x", kind="movie", title="Thief", state=ImportItem.UNMATCHED
        )

        with patch("movies.services.TMDbConnector") as connector_cls:
            connector_cls.return_value.get_movie_details.return_value = {"id": 949, "title": "Heat"}
            self.client.post(reverse("import_choose", args=[self.item.pk]), {"tmdb_id": "949"})
        found = self.client.get(reverse("import_find", args=[self.item.pk]))

        self.item.refresh_from_db()
        self.assertEqual((self.item.state, self.item.movie), (ImportItem.APPLIED, None))
        self.assertRedirects(found, reverse("import_review", args=[self.job.pk]))
        self.assertTrue(ImportItem.objects.filter(pk=other.pk, state=ImportItem.UNMATCHED).exists())

    def test_a_title_written_or_finished_while_its_pick_was_read_from_tmdb_is_left_as_it_is(self):
        heat = Movie.objects.create(tmdb_id=949, title="Heat", overview="", tmdb_poster_path="")

        def written_meanwhile(tmdb_id):
            ImportItem.objects.filter(pk=self.item.pk).update(state=ImportItem.APPLIED)
            return heat

        with patch("imports.services.catalogue_movie", side_effect=written_meanwhile):
            response = self.client.post(
                reverse("import_choose", args=[self.item.pk]), {"tmdb_id": "949"}, follow=True
            )

        self.item.refresh_from_db()
        self.assertEqual((self.item.state, self.item.movie), (ImportItem.APPLIED, None))
        self.assertContains(response, "This title is no longer waiting for you.")

        ImportItem.objects.filter(pk=self.item.pk).update(state=ImportItem.UNMATCHED)

        def finished_meanwhile(tmdb_id):
            ImportJob.objects.filter(pk=self.job.pk).update(state=ImportJob.DONE)
            return heat

        with patch("imports.services.catalogue_movie", side_effect=finished_meanwhile):
            self.client.post(reverse("import_choose", args=[self.item.pk]), {"tmdb_id": "949"})

        self.item.refresh_from_db()
        self.assertEqual((self.item.state, self.item.movie), (ImportItem.UNMATCHED, None))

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

    def test_leaving_out_the_last_title_waiting_finishes_the_import(self):
        other = ImportItem.objects.create(
            job=self.job, source_ref="x", kind="movie", title="Thief", state=ImportItem.UNMATCHED
        )
        leave_other_out = {"leave_out": other.pk}

        response = self.client.post(reverse("import_ticks", args=[self.job.pk]), leave_other_out)

        self.assertEqual(
            [str(said) for said in get_messages(response.wsgi_request)], ["“Thief” is left out."]
        )
        self.assertRedirects(
            response, f"{reverse('import_review', args=[self.job.pk])}#import-doubtful"
        )
        other.refresh_from_db()
        self.job.refresh_from_db()
        self.assertEqual((other.state, self.job.state), (ImportItem.LEFT_OUT, ImportJob.REVIEW))

        self.client.post(reverse("import_skip", args=[self.item.pk]))

        self.item.refresh_from_db()
        self.job.refresh_from_db()
        self.assertEqual((self.item.state, self.job.state), (ImportItem.LEFT_OUT, ImportJob.DONE))

    def test_a_title_left_out_can_be_taken_back(self):
        # As a row left out before the state existed comes out of its migration: with no word.
        ImportItem.objects.filter(pk=self.item.pk).update(state=ImportItem.LEFT_OUT, note="")
        ImportItem.objects.create(
            job=self.job, source_ref="x", kind="movie", title="Thief", state=ImportItem.UNMATCHED
        )
        self.assertContains(
            self.client.get(reverse("import_review", args=[self.job.pk])),
            f'form="import-form" class="btn btn-sm btn-outline-secondary" '
            f'formaction="{reverse("import_ticks", args=[self.job.pk])}" name="take_back" '
            f'value="{self.item.pk}"',
        )

        response = self.client.post(
            reverse("import_ticks", args=[self.job.pk]),
            {"take_back": self.item.pk, "keep": []},
            follow=True,
        )

        self.item.refresh_from_db()
        self.assertEqual((self.item.state, self.item.selected), (ImportItem.UNMATCHED, False))
        self.assertNotEqual(self.item.note, "")
        self.assertContains(response, "“Heat” is back among the titles to check.")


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
        plex = self.client.get(reverse("bring_from", args=["plex"]))
        self.assertContains(plex, "cmd=get_history&amp;user=")
        self.assertContains(plex, 'value="tautulli"')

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
                reverse("import_start"), {"source": "letterboxd", "export": too_big}
            )

        # Drawn again beside the field, not as a message on a redirect.
        self.assertContains(response, "larger than", status_code=400)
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

    def test_an_import_left_open_is_in_the_account_menu_and_its_card_offers_to_finish_it(self):
        job = ImportJob.objects.create(user=self.user, source="letterboxd", state=ImportJob.REVIEW)
        rows = (("a", ImportItem.APPLIED), ("b", ImportItem.DOUBTFUL), ("c", ImportItem.MATCHED))
        for ref, state in rows:
            ImportItem.objects.create(job=job, source_ref=ref, kind="movie", title=ref, state=state)

        with patch("connections.context_processors.titles_waiting_for", return_value=2):
            response = self.client.get(f"{reverse('settings')}?tab=import")

        self.assertContains(response, "Your account, 2 titles to sort, an import to finish")
        # The page's own count of titles to check.
        self.assertContains(
            response,
            '<span class="flex-grow-1">Import to finish</span>'
            '<span class="badge rounded-pill text-bg-primary">1</span>',
        )
        self.assertContains(response, reverse("import_finish", args=[job.pk]))
        self.assertNotContains(response, reverse("import_discard", args=[job.pk]))

        ImportJob.objects.filter(pk=job.pk).update(state=ImportJob.APPLYING)
        writing = self.client.get(f"{reverse('settings')}?tab=import")
        self.assertContains(writing, "1 imported")
        self.assertContains(writing, "See how it is going")

    def test_an_import_already_going_is_offered_instead_of_a_second_one(self):
        job = ImportJob.objects.create(
            user=self.user, source="letterboxd", state=ImportJob.REVIEW, total=3
        )

        response = self.client.get(f"{reverse('settings')}?tab=import")
        page = self.client.get(LETTERBOXD)

        self.assertContains(response, reverse("import_review", args=[job.pk]))
        self.assertContains(page, reverse("import_review", args=[job.pk]))
        self.assertNotContains(page, 'name="export"')
