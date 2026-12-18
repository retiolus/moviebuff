"""The pages of a list, and every write they make."""

from unittest.mock import patch

from django.contrib.auth.models import User
from django.contrib.messages import get_messages
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from fedi.models import FediActivity
from fedi.utils_actor import ensure_activitypub_identity
from lists import services
from lists.models import List, ListEntry, ListMember, Role, Visibility
from movies.models import Movie, Watched
from tv.models import TvShow


def member(username):
    user = User.objects.create_user(username, password="pass-for-tests")
    ensure_activitypub_identity(user, expose=True)
    return user


def deleted_meanwhile():
    """Have the next write find its list deleted by somebody else since the page read it."""
    real = services._locked

    def locked(list_id):
        List.objects.filter(pk=list_id).delete()
        return real(list_id)

    return patch.object(services, "_locked", side_effect=locked)


def taken_off_meanwhile(entry):
    """Have the next write find ``entry`` taken off its list by another editor."""
    real = services._locked

    def locked(list_id):
        ListEntry.objects.filter(pk=entry.pk).delete()
        return real(list_id)

    return patch.object(services, "_locked", side_effect=locked)


def deleted_before_sharing(lst):
    """Have ``lst`` deleted by its owner elsewhere once the share form was read.

    Hooked on the block check: sharing takes no list lock of its own.
    """

    def blocked(*_):
        List.objects.filter(pk=lst.pk).delete()
        return False

    return patch.object(services, "blocked_between", side_effect=blocked)


class ListPagesTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = member("owner")
        cls.editor = member("editor")
        cls.viewer = member("viewer")
        cls.stranger = member("stranger")
        cls.movie = Movie.objects.create(tmdb_id=129, title="Spirited Away")
        cls.other_movie = Movie.objects.create(tmdb_id=128, title="Princess Mononoke")
        cls.show = TvShow.objects.create(tmdb_id=1396, title="Breaking Bad")
        cls.lst = List.objects.create(
            owner=cls.owner, title="Ghibli", visibility=Visibility.PRIVATE
        )
        ListMember.objects.create(list=cls.lst, user=cls.editor, role=Role.EDITOR)
        ListMember.objects.create(list=cls.lst, user=cls.viewer, role=Role.VIEWER)

    def add(self, work, lst=None, by=None):
        field = "movie" if isinstance(work, Movie) else "show"
        lst = lst or self.lst
        position = lst.entries.count()
        return ListEntry.objects.create(
            list=lst, position=position, added_by=by or self.owner, **{field: work}
        )


class AddingToAListTests(ListPagesTestCase):
    def test_a_new_list_is_made_with_the_film_on_it(self):
        self.client.force_login(self.stranger)
        response = self.client.post(
            reverse("list_add", args=["movie", self.movie.pk]),
            {"list": "new", "title": "Comfort", "description": "", "visibility": "followers"},
        )
        self.assertRedirects(response, self.movie.get_absolute_url(), fetch_redirect_response=False)
        lst = List.objects.get(title="Comfort")
        self.assertEqual(lst.owner, self.stranger)
        self.assertEqual(lst.visibility, Visibility.FOLLOWERS)
        self.assertEqual(lst.entries.get().movie, self.movie)

    def test_the_message_leads_to_the_list_and_the_title_and_escapes_them(self):
        self.client.force_login(self.stranger)
        response = self.client.post(
            reverse("list_add", args=["movie", self.movie.pk]),
            {"list": "new", "title": "<b>Mine</b>", "description": "", "visibility": "public"},
        )
        lst = List.objects.get(owner=self.stranger)
        [said] = [str(message) for message in get_messages(response.wsgi_request)]
        self.assertIn(f'<a href="{lst.get_absolute_url()}">&lt;b&gt;Mine&lt;/b&gt;</a>', said)
        self.assertIn(f'<a href="{self.movie.get_absolute_url()}">Spirited Away</a>', said)

    def test_a_series_goes_on_a_list_as_a_whole(self):
        self.client.force_login(self.owner)
        self.client.post(
            reverse("list_add", args=["show", self.show.pk]),
            {"list": str(self.lst.pk), "visibility": "public"},
        )
        entry = self.lst.entries.get()
        self.assertEqual(entry.show, self.show)
        self.assertIsNone(entry.movie)

    def test_a_season_or_an_episode_has_no_way_onto_a_list(self):
        self.client.force_login(self.owner)
        for kind in ("season", "episode"):
            with self.subTest(kind=kind):
                response = self.client.get(reverse("list_add", args=[kind, 1]))
                self.assertEqual(response.status_code, 404)

    def test_an_editor_adds_to_the_list_at_its_end(self):
        self.add(self.other_movie)
        self.client.force_login(self.editor)
        self.client.post(
            reverse("list_add", args=["movie", self.movie.pk]),
            {"list": str(self.lst.pk), "visibility": "public"},
        )
        entry = self.lst.entries.get(movie=self.movie)
        self.assertEqual(entry.added_by, self.editor)
        self.assertEqual(list(self.lst.entries.all()), [self.lst.entries.first(), entry])

    def test_a_list_deleted_while_the_picker_was_open_is_said_to_be_gone(self):
        self.client.force_login(self.owner)
        url = reverse("list_add", args=["movie", self.movie.pk])

        with deleted_meanwhile():
            response = self.client.post(url, {"list": str(self.lst.pk), "visibility": "public"})

        self.assertRedirects(response, url, fetch_redirect_response=False)
        message = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertEqual(message, ["That list was deleted in the meantime."])

    def test_a_viewer_is_not_offered_the_list(self):
        self.client.force_login(self.viewer)
        response = self.client.post(
            reverse("list_add", args=["movie", self.movie.pk]),
            {"list": str(self.lst.pk), "visibility": "public"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(self.lst.entries.exists())

    def test_a_list_already_holding_the_work_is_not_offered_again(self):
        self.add(self.movie)
        self.client.force_login(self.owner)
        response = self.client.get(reverse("list_add", args=["movie", self.movie.pk]))
        choices = [value for value, _ in response.context["form"].fields["list"].choices]
        self.assertNotIn(str(self.lst.pk), choices)
        self.assertContains(response, "Already on:")

    def test_a_new_list_needs_a_name(self):
        self.client.force_login(self.owner)
        response = self.client.post(
            reverse("list_add", args=["movie", self.movie.pk]),
            {"list": "new", "title": " ", "visibility": "public"},
        )
        self.assertContains(response, "Give the new list a name.")

    def test_a_work_comes_off_a_list_from_its_own_page(self):
        self.add(self.show)
        self.client.force_login(self.editor)
        response = self.client.post(
            reverse("list_take_off", args=[self.lst.pk, "show", self.show.pk])
        )
        self.assertRedirects(response, self.show.get_absolute_url(), fetch_redirect_response=False)
        self.assertFalse(self.lst.entries.exists())

    def test_the_film_page_names_the_lists_holding_it(self):
        self.add(self.movie)
        self.client.force_login(self.editor)
        response = self.client.get(self.movie.get_absolute_url())
        self.assertContains(response, reverse("list_add", args=["movie", self.movie.pk]))
        self.assertContains(response, self.lst.get_absolute_url())

    def test_the_series_page_offers_a_list(self):
        self.client.force_login(self.owner)
        add_url = reverse("list_add", args=["show", self.show.pk])
        self.assertContains(self.client.get(self.show.get_absolute_url()), add_url)


class ReadingAListTests(ListPagesTestCase):
    def test_a_private_list_is_hidden_from_strangers(self):
        url = self.lst.get_absolute_url()
        self.assertEqual(self.client.get(url).status_code, 404)
        self.client.force_login(self.stranger)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.client.force_login(self.viewer)
        self.assertEqual(self.client.get(url).status_code, 200)

    def test_a_public_list_is_read_without_an_account(self):
        lst = List.objects.create(owner=self.owner, title="Open", visibility=Visibility.PUBLIC)
        self.add(self.movie, lst=lst)
        self.add(self.show, lst=lst)
        response = self.client.get(lst.get_absolute_url())
        self.assertContains(response, "Spirited Away")
        self.assertContains(response, "Breaking Bad")
        self.assertNotContains(response, reverse("list_edit", args=[lst.pk]))

    def test_anybody_but_its_owner_is_offered_to_report_a_list(self):
        lst = List.objects.create(owner=self.owner, title="Open", visibility=Visibility.PUBLIC)

        visitor = self.client.get(lst.get_absolute_url())
        self.client.force_login(self.stranger)
        member_page = self.client.get(lst.get_absolute_url())
        self.client.force_login(self.owner)
        own = self.client.get(lst.get_absolute_url())

        self.assertContains(visitor, f"{reverse('about_report')}?url=")
        self.assertContains(member_page, f"{reverse('report_account')}?")
        self.assertNotContains(own, "Report…")

    def test_a_list_that_is_not_public_asks_search_engines_not_to_index_it(self):
        self.client.force_login(self.owner)
        for visibility in (Visibility.UNLISTED, Visibility.FOLLOWERS, Visibility.PRIVATE):
            with self.subTest(visibility=visibility):
                lst = List.objects.create(owner=self.owner, title="Kept", visibility=visibility)
                response = self.client.get(lst.get_absolute_url())
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response["X-Robots-Tag"], "noindex")

    def test_a_public_list_may_be_indexed(self):
        lst = List.objects.create(owner=self.owner, title="Open", visibility=Visibility.PUBLIC)
        response = self.client.get(lst.get_absolute_url())
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("X-Robots-Tag", response)

    def test_the_marks_of_a_spoiler_fold_it_here_as_on_every_peer(self):
        folded = '<details class="spoiler"><summary>Spoiler</summary>{}</details>'
        self.lst.description = "Endings. >!She is alive!<"
        self.lst.save()
        entry = self.add(self.movie)
        entry.note = "Watch for >!Rosebud!<"
        entry.save()
        self.client.force_login(self.owner)

        page = self.client.get(self.lst.get_absolute_url())
        tab = self.client.get(reverse("actor", args=["owner"]) + "?tab=lists")

        self.assertContains(page, folded.format("She is alive"), html=True)
        self.assertContains(page, folded.format("Rosebud"), html=True)
        self.assertContains(tab, folded.format("She is alive"), html=True)
        self.assertNotContains(page, "&gt;!She")
        # The note's own field keeps what was typed, for its editors to change.
        self.assertContains(page, "Watch for &gt;!Rosebud!&lt;</textarea>")

    def test_a_viewer_gets_no_way_to_change_it(self):
        self.add(self.movie)
        self.client.force_login(self.viewer)
        response = self.client.get(self.lst.get_absolute_url())
        self.assertNotContains(response, reverse("list_edit", args=[self.lst.pk]))
        self.assertContains(response, "Leave this list")

    def test_reading_a_list_costs_the_same_however_long_it_is(self):
        self.client.force_login(self.editor)
        self.add(self.movie)
        self.add(self.show)

        def queries():
            with CaptureQueriesContext(connection) as ctx:
                self.client.get(self.lst.get_absolute_url())
            return len(ctx.captured_queries)

        # Once before counting: what is read once and then held in the cache is
        # not a cost of the list's length.
        queries()
        short = queries()
        for n in range(10):
            self.add(Movie.objects.create(tmdb_id=1000 + n, title=f"Film {n}"))
            self.add(TvShow.objects.create(tmdb_id=2000 + n, title=f"Series {n}"))
        self.assertEqual(queries(), short)

    def test_the_old_address_of_a_list_still_leads_to_it(self):
        response = self.client.get(f"/movies/custom_watchlist/{self.lst.pk}/")
        self.assertRedirects(
            response, self.lst.get_absolute_url(), status_code=301, fetch_redirect_response=False
        )


class ChangingAListTests(ListPagesTestCase):
    def test_an_editor_renames_it_but_cannot_change_who_reads_it(self):
        self.client.force_login(self.editor)
        self.client.post(
            reverse("list_edit", args=[self.lst.pk]),
            {"title": "Studio Ghibli", "description": "All of them", "visibility": "public"},
        )
        self.lst.refresh_from_db()
        self.assertEqual(self.lst.title, "Studio Ghibli")
        self.assertEqual(self.lst.visibility, Visibility.PRIVATE)

    def test_the_owner_changes_who_reads_it(self):
        self.client.force_login(self.owner)
        self.client.post(
            reverse("list_edit", args=[self.lst.pk]),
            {"title": "Ghibli", "description": "", "visibility": "unlisted"},
        )
        self.lst.refresh_from_db()
        self.assertEqual(self.lst.visibility, Visibility.UNLISTED)

    def test_the_owner_is_told_a_new_audience_takes_the_post_down(self):
        warning = "with its replies and reactions"
        self.client.force_login(self.owner)
        url = reverse("list_edit", args=[self.lst.pk])
        self.assertNotContains(self.client.get(url), warning)

        self.lst.activity = FediActivity.objects.create(
            actor=self.owner.fediactor,
            ap_id="https://example.com/activities/list-post",
            type="Create",
            payload={},
        )
        self.lst.save(update_fields=["activity"])

        self.assertContains(self.client.get(url), warning)
        self.client.force_login(self.editor)
        self.assertNotContains(self.client.get(url), warning)

    def test_a_list_deleted_while_its_form_was_open_is_said_to_be_gone(self):
        self.client.force_login(self.editor)

        with deleted_meanwhile():
            response = self.client.post(
                reverse("list_edit", args=[self.lst.pk]),
                {"title": "Studio Ghibli", "description": ""},
            )

        lists_tab = reverse("actor", args=["editor"]) + "?tab=lists"
        self.assertRedirects(response, lists_tab, fetch_redirect_response=False)
        message = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertEqual(message, ["That list was deleted in the meantime."])

    def test_a_viewer_is_refused_and_a_stranger_told_nothing(self):
        url = reverse("list_edit", args=[self.lst.pk])
        self.client.force_login(self.viewer)
        self.assertEqual(self.client.post(url, {"title": "Mine"}).status_code, 403)
        self.client.force_login(self.stranger)
        self.assertEqual(self.client.post(url, {"title": "Mine"}).status_code, 404)
        self.lst.refresh_from_db()
        self.assertEqual(self.lst.title, "Ghibli")

    def test_entries_move_up_and_down(self):
        first, second, third = (
            self.add(self.movie),
            self.add(self.other_movie),
            self.add(self.show),
        )
        self.client.force_login(self.editor)
        response = self.client.post(
            reverse("list_entry_move", args=[self.lst.pk, third.pk]), {"direction": "up"}
        )
        self.assertRedirects(
            response,
            f"{self.lst.get_absolute_url()}#entry-{third.pk}",
            fetch_redirect_response=False,
        )
        self.assertEqual(list(self.lst.entries.all()), [first, third, second])
        self.client.post(
            reverse("list_entry_move", args=[self.lst.pk, first.pk]), {"direction": "down"}
        )
        self.assertEqual(list(self.lst.entries.all()), [third, first, second])

    def test_the_first_entry_does_not_move_up(self):
        first, second = self.add(self.movie), self.add(self.other_movie)
        self.client.force_login(self.owner)
        self.client.post(
            reverse("list_entry_move", args=[self.lst.pk, first.pk]), {"direction": "up"}
        )
        self.assertEqual(list(self.lst.entries.all()), [first, second])

    def test_a_title_taken_off_while_it_was_being_moved_is_said_to_be_gone(self):
        first, second = self.add(self.movie), self.add(self.other_movie)
        self.client.force_login(self.editor)

        with taken_off_meanwhile(second):
            response = self.client.post(
                reverse("list_entry_move", args=[self.lst.pk, second.pk]), {"direction": "up"}
            )

        self.assertRedirects(response, self.lst.get_absolute_url(), fetch_redirect_response=False)
        message = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertEqual(message, ["That title was taken off the list in the meantime."])
        # The write is undone with the deletion the patch made inside it.
        self.assertEqual(list(self.lst.entries.all()), [first, second])

    def test_a_list_deleted_while_a_title_was_being_moved_is_said_to_be_gone(self):
        entry = self.add(self.movie)
        self.client.force_login(self.editor)

        with deleted_meanwhile():
            response = self.client.post(
                reverse("list_entry_move", args=[self.lst.pk, entry.pk]), {"direction": "down"}
            )

        lists_tab = reverse("actor", args=["editor"]) + "?tab=lists"
        self.assertRedirects(response, lists_tab, fetch_redirect_response=False)
        message = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertEqual(message, ["That list was deleted in the meantime."])

    def test_entries_sharing_a_place_still_move(self):
        # A merge of two films can leave two entries on the same number, and a
        # swap of numbers alone would then change nothing.
        first, second = self.add(self.movie), self.add(self.other_movie)
        ListEntry.objects.update(position=0)
        self.client.force_login(self.owner)
        self.client.post(
            reverse("list_entry_move", args=[self.lst.pk, second.pk]), {"direction": "up"}
        )
        self.assertEqual(list(self.lst.entries.all()), [second, first])

    def test_a_note_is_written_and_cleared(self):
        entry = self.add(self.movie)
        self.client.force_login(self.editor)
        url = reverse("list_entry_note", args=[self.lst.pk, entry.pk])
        self.client.post(url, {"note": "  The bathhouse.  "})
        entry.refresh_from_db()
        self.assertEqual(entry.note, "The bathhouse.")
        self.client.post(url, {"note": ""})
        entry.refresh_from_db()
        self.assertEqual(entry.note, "")

    def test_a_viewer_cannot_touch_the_entries(self):
        entry = self.add(self.movie)
        self.client.force_login(self.viewer)
        for name, data in (
            ("list_entry_delete", {}),
            ("list_entry_move", {"direction": "down"}),
            ("list_entry_note", {"note": "mine"}),
        ):
            with self.subTest(name=name):
                url = reverse(name, args=[self.lst.pk, entry.pk])
                self.assertEqual(self.client.post(url, data).status_code, 403)
        self.assertTrue(ListEntry.objects.filter(pk=entry.pk, note="").exists())

    def test_an_entry_comes_off_the_list(self):
        entry = self.add(self.movie)
        self.client.force_login(self.editor)
        self.client.post(reverse("list_entry_delete", args=[self.lst.pk, entry.pk]))
        self.assertFalse(self.lst.entries.exists())

    def test_an_entry_of_another_list_is_not_reached_through_this_one(self):
        other = List.objects.create(owner=self.stranger, title="Theirs")
        entry = self.add(self.movie, lst=other, by=self.stranger)
        self.client.force_login(self.owner)
        response = self.client.post(reverse("list_entry_delete", args=[self.lst.pk, entry.pk]))
        self.assertEqual(response.status_code, 404)
        self.assertTrue(ListEntry.objects.filter(pk=entry.pk).exists())

    def test_only_the_owner_deletes_it(self):
        url = reverse("list_delete", args=[self.lst.pk])
        self.client.force_login(self.editor)
        self.assertEqual(self.client.post(url).status_code, 403)
        self.client.force_login(self.owner)
        self.client.post(url)
        self.assertFalse(List.objects.filter(pk=self.lst.pk).exists())

    def test_an_editor_leaving_takes_nothing_off_the_list(self):
        self.add(self.movie, by=self.editor)
        self.editor.delete()
        self.assertEqual(self.lst.entries.get().added_by, None)


class SharingAListTests(ListPagesTestCase):
    def share(self, handle, role="viewer"):
        return self.client.post(
            reverse("list_share", args=[self.lst.pk]), {"handle": handle, "role": role}
        )

    def test_the_owner_shares_it_by_username(self):
        self.client.force_login(self.owner)
        response = self.share("@stranger", "editor")
        self.assertRedirects(
            response, reverse("list_share", args=[self.lst.pk]), fetch_redirect_response=False
        )
        self.assertEqual(self.lst.members.get(user=self.stranger).role, Role.EDITOR)

    def test_a_name_differing_only_by_case_goes_to_the_account_typed(self):
        twin = member("Viewer")
        self.client.force_login(self.owner)
        self.share("Viewer", "editor")
        self.assertEqual(self.lst.members.get(user=twin).role, Role.EDITOR)
        self.assertEqual(self.lst.members.get(user=self.viewer).role, Role.VIEWER)

    def test_sharing_again_changes_what_they_can_do(self):
        self.client.force_login(self.owner)
        self.share("viewer", "editor")
        self.assertEqual(self.lst.members.get(user=self.viewer).role, Role.EDITOR)
        self.assertEqual(self.lst.members.count(), 2)

    def test_what_cannot_be_shared_with_says_why(self):
        self.client.force_login(self.owner)
        for handle, said in (
            ("nobody", "No account here is called @nobody."),
            ("@someone@mastodon.example", "Only accounts on this server can be added for now."),
            ("owner", "This list is already yours."),
        ):
            with self.subTest(handle=handle):
                self.assertContains(self.share(handle), said)

    def said_gone(self, response):
        lists_tab = reverse("actor", args=["owner"]) + "?tab=lists"
        self.assertRedirects(response, lists_tab, fetch_redirect_response=False)
        message = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertEqual(message, ["That list was deleted in the meantime."])

    def test_a_list_deleted_while_it_was_being_shared_is_said_to_be_gone(self):
        self.client.force_login(self.owner)

        with deleted_before_sharing(self.lst):
            response = self.share("stranger", "editor")

        self.said_gone(response)
        self.assertFalse(self.lst.members.filter(user=self.stranger).exists())

    def test_a_list_deleted_while_a_role_was_being_changed_is_said_to_be_gone(self):
        viewer = self.lst.members.get(user=self.viewer)
        self.client.force_login(self.owner)

        with deleted_before_sharing(self.lst):
            response = self.client.post(
                reverse("list_member_role", args=[self.lst.pk, viewer.pk]), {"role": "editor"}
            )

        self.said_gone(response)
        viewer.refresh_from_db()
        self.assertEqual(viewer.role, Role.VIEWER)

    def test_an_editor_does_not_decide_who_is_on_it(self):
        self.client.force_login(self.editor)
        self.assertEqual(self.share("stranger").status_code, 403)
        viewer = self.lst.members.get(user=self.viewer)
        url = reverse("list_member_remove", args=[self.lst.pk, viewer.pk])
        self.assertEqual(self.client.post(url).status_code, 403)
        url = reverse("list_member_role", args=[self.lst.pk, viewer.pk])
        self.assertEqual(self.client.post(url, {"role": "editor"}).status_code, 403)

    def test_the_owner_changes_a_role_and_removes_someone(self):
        viewer = self.lst.members.get(user=self.viewer)
        # A face of their own, so the stand-in can only be the one on the row.
        self.owner.userprofile.avatar_url = "https://example.com/owner.png"
        self.owner.userprofile.save()
        self.client.force_login(self.owner)
        page = self.client.get(reverse("list_share", args=[self.lst.pk]))
        self.assertContains(page, reverse("list_member_role", args=[self.lst.pk, viewer.pk]))
        self.assertContains(page, reverse("actor", args=[self.viewer.username]))
        # Drawn as every other list of accounts is, face included.
        self.assertContains(page, 'src="/static/img/avatar-default.png"')
        self.client.post(
            reverse("list_member_role", args=[self.lst.pk, viewer.pk]), {"role": "editor"}
        )
        viewer.refresh_from_db()
        self.assertEqual(viewer.role, Role.EDITOR)
        self.client.post(reverse("list_member_remove", args=[self.lst.pk, viewer.pk]))
        self.assertFalse(self.lst.members.filter(user=self.viewer).exists())

    def test_somebody_on_a_list_leaves_it_and_can_no_longer_read_it(self):
        viewer = self.lst.members.get(user=self.viewer)
        self.client.force_login(self.viewer)
        self.client.post(reverse("list_member_remove", args=[self.lst.pk, viewer.pk]))
        self.assertEqual(self.client.get(self.lst.get_absolute_url()).status_code, 404)


class ProfileListsTabTests(ListPagesTestCase):
    def tab(self, user):
        return self.client.get(reverse("actor", args=[user.username]) + "?tab=lists")

    def test_a_visitor_sees_the_open_lists_only(self):
        out_loud = List.objects.create(
            owner=self.owner, title="Out loud", visibility=Visibility.PUBLIC
        )
        self.add(self.movie, lst=out_loud)
        response = self.tab(self.owner)
        self.assertContains(response, "Out loud")
        self.assertNotContains(response, "Ghibli")
        # Its name and its poster open the list, not the title.
        self.assertContains(response, f'href="{out_loud.get_absolute_url()}"', count=2)
        self.assertNotContains(response, f'href="{self.movie.get_absolute_url()}"')

    def test_an_unlisted_list_keeps_the_tab_out_of_search_engines(self):
        List.objects.create(owner=self.owner, title="Out loud", visibility=Visibility.PUBLIC)
        self.assertNotIn("X-Robots-Tag", self.tab(self.owner))
        List.objects.create(owner=self.owner, title="By the link", visibility=Visibility.UNLISTED)

        response = self.tab(self.owner)

        self.assertContains(response, "By the link")
        self.assertEqual(response["X-Robots-Tag"], "noindex")

    def test_somebody_on_a_private_list_sees_it_on_its_owner_page(self):
        self.client.force_login(self.viewer)
        self.assertContains(self.tab(self.owner), "Ghibli")

    def test_a_member_page_lists_what_was_shared_with_them(self):
        self.client.force_login(self.editor)
        response = self.tab(self.editor)
        self.assertContains(response, "Shared with you")
        self.assertContains(response, "Ghibli")
        self.assertEqual(response.context["counts"]["lists"], 1)


class ReadingAListByTests(ListPagesTestCase):
    """A list is ordered and narrowed by the controls a shelf is."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.lst.visibility = Visibility.PUBLIC
        cls.lst.save()
        cls.old = Movie.objects.create(
            tmdb_id=1, title="Akira", release_date="1988-07-16", genres=["Animation"]
        )
        cls.new = Movie.objects.create(
            tmdb_id=2, title="Belle", release_date="2021-07-16", genres=["Drama"]
        )
        cls.series = TvShow.objects.create(
            tmdb_id=3, title="Cowboy Bebop", first_air_date="1998-04-03", genres=["Animation"]
        )

    def setUp(self):
        for work in (self.new, self.series, self.old):
            self.add(work)

    def titles(self, query=""):
        response = self.client.get(f"{self.lst.get_absolute_url()}?{query}")
        return [card["title"] for card in response.context["page_obj"]]

    def test_a_list_opens_in_the_order_its_editors_chose(self):
        self.assertEqual(self.titles(), ["Belle", "Cowboy Bebop", "Akira"])

    def test_it_is_read_by_release_date_and_by_name(self):
        self.assertEqual(self.titles("sort=released"), ["Belle", "Cowboy Bebop", "Akira"])
        self.assertEqual(self.titles("sort=released&order=asc"), ["Akira", "Cowboy Bebop", "Belle"])
        self.assertEqual(self.titles("sort=title"), ["Akira", "Belle", "Cowboy Bebop"])

    def test_it_is_narrowed_by_genre_and_decade(self):
        self.assertEqual(self.titles("genre=Animation"), ["Cowboy Bebop", "Akira"])
        self.assertEqual(self.titles("decade=1980"), ["Akira"])

    def test_a_title_keeps_its_place_on_the_list_whatever_it_is_read_by(self):
        response = self.client.get(f"{self.lst.get_absolute_url()}?sort=title")
        self.assertEqual([card["rank"] for card in response.context["page_obj"]], [3, 1, 2])

    def test_the_reader_orders_it_by_their_own_grade(self):
        Watched.objects.create(
            user=self.viewer, movie=self.old, watched_date=timezone.now(), rating=5.0
        )
        Watched.objects.create(
            user=self.viewer, movie=self.new, watched_date=timezone.now(), rating=2.0
        )
        self.client.force_login(self.viewer)
        self.assertEqual(self.titles("sort=rating"), ["Akira", "Belle", "Cowboy Bebop"])

    def test_a_reader_without_an_account_is_not_offered_their_own_grade(self):
        response = self.client.get(f"{self.lst.get_absolute_url()}?sort=rating")
        self.assertEqual(response.context["shelf"]["sort"], "position")
        keys = [option["key"] for option in response.context["shelf"]["options"]]
        self.assertNotIn("rating", keys)
        self.assertNotIn("seen", keys)

    def test_a_list_has_no_activity_view_to_lose_its_controls_to(self):
        response = self.client.get(f"{self.lst.get_absolute_url()}?view=activity")
        self.assertEqual(response.context["shelf"]["view"], "posters")

    def test_titles_move_only_while_the_list_is_read_in_its_own_order(self):
        self.client.force_login(self.editor)
        url = self.lst.get_absolute_url()
        self.assertTrue(self.client.get(url).context["can_reorder"])
        for query in ("sort=title", "order=desc", "genre=Animation"):
            with self.subTest(query=query):
                self.assertFalse(self.client.get(f"{url}?{query}").context["can_reorder"])

    def test_an_edit_comes_back_to_the_reading_it_was_made_in(self):
        entry = self.lst.entries.get(movie=self.old)
        self.client.force_login(self.editor)
        response = self.client.post(
            reverse("list_entry_note", args=[self.lst.pk, entry.pk]),
            {"note": "First", "reading": "sort=title&page=2&evil=1"},
        )
        self.assertRedirects(
            response,
            f"{self.lst.get_absolute_url()}?sort=title#entry-{entry.pk}",
            fetch_redirect_response=False,
        )
