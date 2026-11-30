"""Making the member's own lists once an import's titles are written."""

import io
import json
import zipfile
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase

from imports import decisions, own_lists, selectors, services
from imports.models import ImportItem, ImportJob
from lists.models import List, ListEntry, Visibility
from lists.services import list_create
from movies.models import Movie
from tv.models import TvSeason, TvShow


class ListWritingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("member", password="x")
        cls.heat = Movie.objects.create(tmdb_id=949, title="Heat", overview="", tmdb_poster_path="")
        cls.thief = Movie.objects.create(
            tmdb_id=11524, title="Thief", overview="", tmdb_poster_path=""
        )
        cls.show = TvShow.objects.create(tmdb_id=95396, title="Severance")
        cls.season = TvSeason.objects.create(show=cls.show, season_number=1, episode_count=0)

    def job(self, *drafts):
        return ImportJob.objects.create(
            user=self.user, source="jellyfin", total=1, lists=list(drafts)
        )

    def item(self, job, ref, lists, selected=True, **work):
        return ImportItem.objects.create(
            job=job,
            source_ref=ref,
            kind="tv" if "show" in work else "movie",
            title=ref,
            shelf="",
            lists=lists,
            state=ImportItem.MATCHED,
            selected=selected,
            **work,
        )

    def test_a_list_is_made_in_its_own_order_with_its_notes_and_its_audience(self):
        job = self.job(
            {
                "ref": "5",
                "title": "Heists",
                "description": "Best ones.",
                "visibility": Visibility.FOLLOWERS,
                "skipped": 2,
            }
        )
        self.item(job, "movie:1", [["5", 2, "The diner scene."]], movie=self.heat)
        self.item(job, "movie:2", [["5", 3, ""]], movie=self.thief)
        self.item(job, "show:7", [["5", 1, ""]], show=self.show)

        services.apply(job)

        made = List.objects.get(owner=self.user)
        self.assertEqual(made.title, "Heists")
        self.assertEqual(made.description, "Best ones.")
        self.assertEqual(made.visibility, Visibility.FOLLOWERS)
        self.assertEqual(
            [entry.work for entry in made.entries.all()], [self.show, self.heat, self.thief]
        )
        self.assertEqual(made.entries.get(movie=self.heat).note, "The diner scene.")
        self.assertEqual(selectors.made_lists(job), [{"list": made, "skipped": 2}])
        self.assertEqual(job.items.get(source_ref="movie:2").outcome, "Kept for your lists.")

    def test_each_part_of_an_import_adds_its_titles_to_the_list_the_first_part_made(self):
        job = self.job({"ref": "5", "title": "Heists"})
        self.item(job, "movie:1", [["5", 2, ""]], movie=self.heat)
        self.item(job, "show:7", [["5", 3, ""]], show=self.show)
        thief = self.item(job, "movie:2", [["5", 1, ""]], selected=False, movie=self.thief)
        services.apply(job)
        made = List.objects.get(owner=self.user)
        made.entries.get(show=self.show).delete()
        ImportItem.objects.filter(pk=thief.pk).update(selected=True)

        services.apply(job)

        # Not one more list, nothing the member took off it put back, and the file's order kept.
        self.assertEqual([entry.work for entry in made.entries.all()], [self.thief, self.heat])
        self.assertEqual(List.objects.filter(owner=self.user).count(), 1)

    def test_a_part_whose_run_was_cut_before_its_lists_fills_them_at_the_finish(self):
        job = self.job({"ref": "5", "title": "Heists"})
        ImportJob.objects.filter(pk=job.pk).update(state=ImportJob.REVIEW)
        heat = self.item(job, "movie:1", [["5", 1, ""]], movie=self.heat)
        ImportItem.objects.filter(pk=heat.pk).update(state=ImportItem.APPLIED)

        decisions.finish(job)

        self.assertEqual([entry.work for entry in List.objects.get().entries.all()], [self.heat])

    def test_a_list_the_member_deleted_between_two_parts_is_not_made_again(self):
        job = self.job({"ref": "5", "title": "Heists"})
        self.item(job, "movie:1", [["5", 1, ""]], movie=self.heat)
        thief = self.item(job, "movie:2", [["5", 2, ""]], selected=False, movie=self.thief)
        services.apply(job)
        List.objects.filter(owner=self.user).delete()
        ImportItem.objects.filter(pk=thief.pk).update(selected=True)

        services.apply(job)

        self.assertFalse(List.objects.filter(owner=self.user).exists())

    def test_a_list_of_the_same_name_and_audience_is_completed_rather_than_doubled(self):
        held = list_create(owner=self.user, title="heists", visibility=Visibility.PUBLIC)
        job = self.job({"ref": "5", "title": "Heists", "visibility": Visibility.PUBLIC})
        self.item(job, "movie:1", [["5", 1, ""]], movie=self.heat)

        services.apply(job)

        self.assertEqual(List.objects.filter(owner=self.user).count(), 1)
        self.assertEqual(held.entries.get().movie, self.heat)

    def test_a_private_list_never_completes_a_public_one_of_the_same_name(self):
        held = list_create(owner=self.user, title="heists", visibility=Visibility.PUBLIC)
        job = self.job({"ref": "5", "title": "Heists", "visibility": Visibility.PRIVATE})
        self.item(job, "movie:1", [["5", 1, ""]], movie=self.heat)

        services.apply(job)

        self.assertFalse(held.entries.exists())
        made = List.objects.get(owner=self.user, visibility=Visibility.PRIVATE)
        self.assertEqual(made.entries.get().movie, self.heat)

    def test_two_lists_of_one_name_in_the_file_stay_two_lists(self):
        job = self.job(
            {"ref": "5", "title": "Heists", "visibility": Visibility.PRIVATE},
            {"ref": "6", "title": "heists", "visibility": Visibility.PRIVATE},
        )
        self.item(job, "movie:1", [["5", 1, ""]], movie=self.heat)
        self.item(job, "movie:2", [["6", 1, ""]], movie=self.thief)

        services.apply(job)

        self.assertEqual(
            sorted(entry.movie.title for entry in ListEntry.objects.filter(list__owner=self.user)),
            ["Heat", "Thief"],
        )
        self.assertEqual(List.objects.filter(owner=self.user).count(), 2)

    def test_what_the_member_unticked_or_a_season_is_left_off(self):
        job = self.job({"ref": "5", "title": "Heists", "visibility": Visibility.PRIVATE})
        self.item(job, "movie:1", [["5", 1, ""]], movie=self.heat)
        self.item(job, "movie:2", [["5", 2, ""]], selected=False, movie=self.thief)
        self.item(job, "season:7:1", [["5", 3, ""]], show=self.show, season=self.season)

        services.apply(job)

        made = List.objects.get(owner=self.user)
        self.assertEqual([entry.work for entry in made.entries.all()], [self.heat])

    def test_a_list_none_of_whose_titles_were_kept_is_not_made(self):
        job = self.job({"ref": "5", "title": "Heists", "visibility": Visibility.PRIVATE})
        self.item(job, "movie:1", [["5", 1, ""]], selected=False, movie=self.heat)

        services.apply(job)

        self.assertFalse(List.objects.filter(owner=self.user).exists())

    def test_a_list_that_cannot_be_made_keeps_neither_the_import_nor_the_next_one_back(self):
        job = self.job(
            {"ref": "5", "title": "Broken", "visibility": Visibility.PRIVATE},
            {"ref": "6", "title": "Heists", "visibility": Visibility.PRIVATE},
        )
        self.item(job, "movie:1", [["5", 1, ""], ["6", 1, ""]], movie=self.heat)
        made = own_lists._own_list

        def refuse_the_first(user, draft, made_here):
            if draft["ref"] == "5":
                raise ValueError("refused")
            return made(user, draft, made_here)

        with (
            patch.object(own_lists, "_own_list", side_effect=refuse_the_first),
            self.assertLogs("imports.own_lists", "ERROR"),
        ):
            services.apply(job)

        job.refresh_from_db()
        self.assertEqual(job.state, ImportJob.DONE)
        self.assertEqual(list(List.objects.values_list("title", flat=True)), ["Heists"])

    def test_the_lists_a_trakt_export_holds_wait_on_the_job(self):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as zf:
            zf.writestr(
                "lists-lists.json",
                json.dumps(
                    [{"name": "Heists", "privacy": "public", "ids": {"trakt": 5, "slug": "heists"}}]
                ),
            )
            zf.writestr(
                "lists-list-5-heists.json",
                json.dumps(
                    [
                        {
                            "rank": 1,
                            "type": "movie",
                            "movie": {"title": "Heat", "ids": {"trakt": 1, "tmdb": 949}},
                        }
                    ]
                ),
            )
        buffer.seek(0)

        job = services.start(self.user, "trakt", buffer, filename="trakt-export-member.zip")

        self.assertEqual(
            job.lists,
            [
                {
                    "ref": "5",
                    "title": "Heists",
                    "description": "",
                    "visibility": Visibility.PUBLIC,
                    "skipped": 0,
                }
            ],
        )
        self.assertEqual(job.items.get().lists, [["5", 1, ""]])
        self.assertFalse(job.partial)

    def test_an_export_trakt_could_not_finish_is_filed_as_partial(self):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as zf:
            zf.writestr(
                "ratings-movies.json",
                json.dumps([{"rating": 8, "movie": {"title": "Heat", "ids": {"trakt": 1}}}]),
            )
            zf.writestr("_errors.json", "[]")
        buffer.seek(0)

        job = services.start(self.user, "trakt", buffer)

        self.assertTrue(job.partial)
