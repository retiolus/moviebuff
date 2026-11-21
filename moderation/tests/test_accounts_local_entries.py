"""Taking an entry of a member down: each kind goes through its owning app and is withdrawn."""

from datetime import timedelta
from unittest.mock import patch
from urllib.parse import quote

from django.test import override_settings
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.translation import gettext

from fedi.models import FediActivity, FediReply
from lists.services import QUIET, list_create, list_publish
from moderation.models import AccountDecision, DecisionKind, ModerationAction
from moderation.selectors_members import ENTRY_LABELS
from movies.models import Movie, Watched, Watchlist
from tv.models import TvEpisode, TvProgress, TvSeason, TvShow, TvWatch, TvWatchlist, TvWatchSession
from tv.services.progress import set_progress
from tv.services.viewings import quick_watch
from tv.services.watchlist import set_watchlist
from users.models import get_or_create_profile

from .harness import a_member
from .test_accounts_local import LocalAccountsTestCase

OLD = timezone.now() - timedelta(days=2)


class EntryTests(LocalAccountsTestCase):
    def setUp(self):
        super().setUp()
        self.film = Movie.objects.create(tmdb_id=438631, title="Dune", overview="")
        show = TvShow.objects.create(tmdb_id=10, title="Severance")
        self.season = TvSeason.objects.create(show=show, season_number=1, episode_count=3)
        self.episodes = [
            TvEpisode.objects.create(season=self.season, episode_number=n) for n in (1, 2, 3)
        ]
        self.show = show

    def remove_url(self, ref):
        return reverse("moderation_local_entry_remove", args=["alice"]) + f"?entry={quote(ref)}"

    def remove(self, ref, **fields):
        url = reverse("moderation_local_entry_remove", args=["alice"])
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(url, {"entry": ref, **fields})

    def assert_removed_and_told(self, ref, *, kind, title):
        self.assertEqual(self.client.get(self.remove_url(ref)).status_code, 200)
        done = self.remove(ref, reason="Not here.", rules=[self.rule.pk])

        self.assertRedirects(done, self.page() + "#entries", fetch_redirect_response=False)
        decision = AccountDecision.objects.get(kind=DecisionKind.REMOVE)
        self.assertEqual(decision.entry["kind"], kind)
        self.assertEqual(decision.entry["title"], title)
        self.assertEqual(decision.reason, "Not here.")
        self.assertEqual(decision.rules, [{"id": self.rule.pk, "text": "Be kind"}])
        line = ModerationAction.objects.get(kind=ModerationAction.Kind.ENTRY_REMOVED)
        self.assertEqual((line.target_label, line.target_ref), ("alice", f"user:{self.alice.pk}"))
        self.assertEqual(line.data["entry"], {"kind": kind, "title": title})

    def assert_withdrawn(self, activity):
        self.assertIsNotNone(activity)
        activity.refresh_from_db()
        self.assertEqual(activity.type, "Delete")
        self.assertIsNotNone(activity.deleted_at)

    @override_settings(EMAIL_HOST="smtp.example.com")
    def test_the_removal_mail_names_the_kind_in_the_members_language(self):
        self.alice.email = "alice@example.org"
        self.alice.save()
        profile = get_or_create_profile(self.alice)
        profile.language = "fr"
        profile.save(update_fields=["language"])
        entry = Watched.objects.create(user=self.alice, movie=self.film, watched_date=OLD)
        entry.refresh_from_db()
        with translation.override("fr"):
            in_french = str(ENTRY_LABELS["film"])
        with translation.override("en"):
            in_english = gettext("Movie viewing")
        self.assertNotEqual(in_french, in_english)

        with (
            translation.override("en"),
            patch("moviebuff.tasks.send_mail.apply_async") as queued,
        ):
            self.remove(f"film:{entry.pk}", reason="Not here.")

        body = queued.call_args.kwargs["args"][2]
        self.assertIn(in_french, body)
        self.assertNotIn(in_english, body)

    def test_a_film_viewing_is_deleted_for_good_even_an_old_one_and_its_note_withdrawn(self):
        entry = Watched.objects.create(
            user=self.alice, movie=self.film, watched_date=OLD, rating=4.0, review="Great"
        )
        Watched.all_viewings.filter(pk=entry.pk).update(created_at=OLD)
        entry.refresh_from_db()
        activity = entry.activity
        self.assertTrue(entry.ap_object_id)

        self.assert_removed_and_told(f"film:{entry.pk}", kind="film", title="Dune")

        self.assertFalse(Watched.all_viewings.filter(pk=entry.pk).exists())
        self.assert_withdrawn(activity)

    def test_a_viewing_the_member_took_back_whose_post_still_stands_can_still_be_removed(self):
        entry = Watched.objects.create(
            user=self.alice, movie=self.film, watched_date=OLD, rating=4.0, review="Great"
        )
        Watched.all_viewings.filter(pk=entry.pk).update(created_at=OLD, removed_at=timezone.now())
        entry.refresh_from_db()

        self.assertContains(self.client.get(self.page()), self.remove_url(f"film:{entry.pk}"))
        self.assert_removed_and_told(f"film:{entry.pk}", kind="film", title="Dune")

        self.assertFalse(Watched.all_viewings.filter(pk=entry.pk).exists())

    def test_a_film_on_the_watchlist_is_deleted_and_its_note_withdrawn(self):
        entry = Watchlist.objects.create(user=self.alice, movie=self.film)
        entry.refresh_from_db()
        activity = FediActivity.objects.filter(payload__object__id=entry.ap_object_id).first()
        self.assertIsNotNone(activity)

        self.assert_removed_and_told(
            f"film_watchlist:{entry.pk}", kind="film_watchlist", title="Dune"
        )

        self.assertFalse(Watchlist.objects.filter(pk=entry.pk).exists())
        self.assert_withdrawn(activity)

    def test_a_series_viewing_is_deleted_for_good_and_its_note_withdrawn(self):
        entry = quick_watch(self.alice, self.season)
        TvWatch.all_viewings.filter(pk=entry.pk).update(created_at=OLD)
        entry.refresh_from_db()
        activity = entry.activity
        self.assertTrue(entry.ap_object_id)

        self.assert_removed_and_told(
            f"show_viewing:{entry.pk}", kind="show_viewing", title="Severance S01"
        )

        self.assertFalse(TvWatch.all_viewings.filter(pk=entry.pk).exists())
        self.assert_withdrawn(activity)

    def test_a_series_on_the_watchlist_is_cleared_and_its_note_withdrawn(self):
        entry = set_watchlist(self.alice, self.show)
        TvWatchlist.objects.filter(pk=entry.pk).update(added_date=OLD)
        entry.refresh_from_db()
        activity = entry.activity
        self.assertTrue(entry.ap_object_id)

        self.assert_removed_and_told(
            f"show_watchlist:{entry.pk}", kind="show_watchlist", title="Severance"
        )

        self.assertFalse(TvWatchlist.objects.filter(pk=entry.pk).exists())
        self.assert_withdrawn(activity)

    def test_a_standing_the_member_typed_is_cleared_and_its_note_withdrawn(self):
        entry = set_progress(self.alice, self.show, TvProgress.WATCHING)
        entry.refresh_from_db()
        activity = entry.activity
        self.assertTrue(entry.ap_object_id)

        self.assert_removed_and_told(
            f"show_standing:{entry.pk}", kind="show_standing", title="Severance"
        )

        self.assertFalse(TvProgress.objects.filter(pk=entry.pk).exists())
        self.assert_withdrawn(activity)

    def test_a_run_of_episodes_goes_with_every_episode_in_it_and_the_one_note_that_told_of_them(
        self,
    ):
        quick_watch(self.alice, self.episodes[0])
        quick_watch(self.alice, self.episodes[1])
        run = TvWatchSession.objects.get()
        activity = run.activity
        self.assertTrue(run.ap_object_id)

        self.assert_removed_and_told(f"show_run:{run.pk}", kind="show_run", title="Severance S01")

        self.assertFalse(TvWatchSession.objects.exists())
        self.assertFalse(TvWatch.all_viewings.filter(user=self.alice).exists())
        self.assert_withdrawn(activity)

    def test_a_list_is_deleted_and_its_post_withdrawn(self):
        lst = list_create(
            owner=self.alice,
            title="Desert films",
            visibility="public",
            first_work=self.film,
            by=self.alice,
        )
        lst.refresh_from_db()
        list_publish(list_id=lst.pk, now=lst.updated_at + QUIET)
        lst.refresh_from_db()
        activity = lst.activity
        self.assertIsNotNone(activity)

        self.assert_removed_and_told(f"list:{lst.pk}", kind="list", title="Desert films")

        self.assertFalse(type(lst).objects.filter(pk=lst.pk).exists())
        self.assert_withdrawn(activity)

    def test_an_answer_is_withdrawn_the_way_its_author_taking_it_back_would(self):
        reply = FediReply.objects.create(
            parent_note_id="https://peer.example/notes/1",
            ap_id=f"https://example.com/notes/{self.alice.pk}-answer",
            author_actor_id=self.alice.fediactor.actor_id,
            content_html="<p>Rude</p><p>words, isn&#x27;t it</p>",
            published=timezone.now(),
        )

        self.assert_removed_and_told(
            f"answer:{reply.pk}", kind="answer", title="Rude words, isn't it"
        )

        reply.refresh_from_db()
        self.assertIsNotNone(reply.deleted_at)

    def test_what_is_not_the_members_or_not_there_is_answered_404(self):
        bob = a_member("bob")
        theirs = Watched.objects.create(user=bob, movie=self.film, watched_date=OLD)

        for ref in (f"film:{theirs.pk}", "film:999999", "nonsense:1", "film:x", ""):
            with self.subTest(ref=ref):
                self.assertEqual(self.client.get(self.remove_url(ref)).status_code, 404)
                self.assertEqual(self.remove(ref).status_code, 404)
        self.assertTrue(Watched.all_viewings.filter(pk=theirs.pk).exists())

    def test_an_entry_of_a_member_out_of_reach_is_not_removed(self):
        film = Watched.objects.create(user=self.mod, movie=self.film, watched_date=OLD)

        refused = self.client.post(
            reverse("moderation_local_entry_remove", args=["mod"]), {"entry": f"film:{film.pk}"}
        )

        self.assertEqual(refused.status_code, 403)
        self.assertTrue(Watched.all_viewings.filter(pk=film.pk).exists())

    def test_the_page_lists_the_latest_entries_each_with_its_remove_link(self):
        entry = Watched.objects.create(user=self.alice, movie=self.film, watched_date=OLD)

        page = self.client.get(self.page())

        self.assertContains(page, "Dune")
        self.assertContains(page, self.remove_url(f"film:{entry.pk}"))
