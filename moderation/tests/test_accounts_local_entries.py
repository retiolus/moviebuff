"""Taking an entry of a member down: each kind goes through its owning app and is withdrawn."""

from datetime import timedelta
from unittest.mock import patch
from urllib.parse import quote

from django.test import override_settings
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.translation import gettext

from fedi.models import FediActivity, FediFollower, FediLike, FediRemoteActor, FediReply
from lists.services import QUIET, list_create, list_publish
from moderation.models import AccountDecision, DecisionKind, ModerationAction
from moderation.selectors_members import ENTRY_LABELS
from moderation.services.local_accounts import entry_remove
from movies.models import Movie, Watched, Watchlist
from movies.tests.factories import logged, shelved
from tv.models import TvEpisode, TvProgress, TvSeason, TvShow, TvWatch, TvWatchlist, TvWatchSession
from tv.services.notes import said
from tv.services.progress import set_progress
from tv.services.publishing import watch_written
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
        entry = logged(user=self.alice, movie=self.film, watched_date=OLD)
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

    def assert_kept_without_a_post(self, row):
        row.refresh_from_db()
        self.assertEqual(row.ap_object_id, "")

    def test_a_film_viewing_keeps_its_date_and_grade_and_loses_its_post_and_review(self):
        entry = logged(
            user=self.alice,
            movie=self.film,
            watched_date=OLD,
            rating=4.0,
            review="Great",
            spoiler=True,
        )
        Watched.all_viewings.filter(pk=entry.pk).update(created_at=OLD)
        entry.refresh_from_db()
        activity = entry.activity
        self.assertTrue(entry.ap_object_id)

        self.assert_removed_and_told(f"film:{entry.pk}", kind="film", title="Dune")

        self.assert_kept_without_a_post(entry)
        self.assertIsNone(entry.removed_at)
        self.assertEqual((entry.watched_date, entry.rating), (OLD, 4.0))
        self.assertEqual((entry.review, entry.spoiler), ("", False))
        self.assert_withdrawn(activity)

    def test_a_viewing_the_member_took_back_whose_post_still_stands_can_still_be_removed(self):
        entry = logged(
            user=self.alice, movie=self.film, watched_date=OLD, rating=4.0, review="Great"
        )
        Watched.all_viewings.filter(pk=entry.pk).update(created_at=OLD, removed_at=timezone.now())
        entry.refresh_from_db()
        activity = entry.activity

        self.assertContains(self.client.get(self.page()), self.remove_url(f"film:{entry.pk}"))
        self.assert_removed_and_told(f"film:{entry.pk}", kind="film", title="Dune")

        self.assert_kept_without_a_post(entry)
        self.assertIsNotNone(entry.removed_at)
        self.assert_withdrawn(activity)

    def test_a_film_on_the_watchlist_stays_and_its_note_is_withdrawn(self):
        entry = shelved(user=self.alice, movie=self.film)
        entry.refresh_from_db()
        activity = FediActivity.objects.filter(payload__object__id=entry.ap_object_id).first()
        self.assertIsNotNone(activity)

        self.assert_removed_and_told(
            f"film_watchlist:{entry.pk}", kind="film_watchlist", title="Dune"
        )

        self.assert_kept_without_a_post(entry)
        self.assertTrue(Watchlist.objects.live().filter(pk=entry.pk).exists())
        self.assert_withdrawn(activity)

    def test_a_series_viewing_and_its_episodes_stay_and_its_note_is_withdrawn(self):
        entry = quick_watch(self.alice, self.season)
        TvWatch.all_viewings.filter(pk=entry.pk).update(created_at=OLD, review="Dull")
        entry.refresh_from_db()
        activity = entry.activity
        self.assertTrue(entry.ap_object_id)

        self.assert_removed_and_told(
            f"show_viewing:{entry.pk}", kind="show_viewing", title="Severance S01"
        )

        self.assert_kept_without_a_post(entry)
        self.assertEqual(entry.review, "")
        self.assertEqual(TvWatch.objects.filter(user=self.alice, episode__isnull=False).count(), 3)
        self.assert_withdrawn(activity)

    def test_a_series_on_the_watchlist_stays_and_its_note_is_withdrawn(self):
        entry = set_watchlist(self.alice, self.show)
        TvWatchlist.objects.filter(pk=entry.pk).update(added_date=OLD)
        entry.refresh_from_db()
        activity = entry.activity
        self.assertTrue(entry.ap_object_id)

        self.assert_removed_and_told(
            f"show_watchlist:{entry.pk}", kind="show_watchlist", title="Severance"
        )

        self.assert_kept_without_a_post(entry)
        self.assertTrue(TvWatchlist.objects.live().filter(pk=entry.pk).exists())
        self.assert_withdrawn(activity)

    def test_a_standing_the_member_typed_stays_and_its_note_is_withdrawn(self):
        entry = set_progress(self.alice, self.show, TvProgress.WATCHING)
        entry.refresh_from_db()
        activity = entry.activity
        self.assertTrue(entry.ap_object_id)

        self.assert_removed_and_told(
            f"show_standing:{entry.pk}", kind="show_standing", title="Severance"
        )

        self.assert_kept_without_a_post(entry)
        self.assertEqual(entry.state, TvProgress.WATCHING)
        self.assert_withdrawn(activity)

    def test_an_evening_keeps_its_episodes_and_closes_and_its_one_note_is_withdrawn(self):
        quick_watch(self.alice, self.episodes[0])
        quick_watch(self.alice, self.episodes[1])
        run = TvWatchSession.objects.get()
        activity = run.activity
        self.assertTrue(run.ap_object_id)

        self.assert_removed_and_told(f"show_run:{run.pk}", kind="show_run", title="Severance S01")

        self.assert_kept_without_a_post(run)
        self.assertIsNotNone(run.closed_at)
        self.assertEqual(TvWatch.objects.filter(user=self.alice, session=run).count(), 2)
        self.assert_withdrawn(activity)

    def test_an_episode_ticked_after_its_evening_was_removed_opens_one_of_its_own(self):
        quick_watch(self.alice, self.episodes[0])
        run = TvWatchSession.objects.get()
        self.remove(f"show_run:{run.pk}")

        with self.captureOnCommitCallbacks(execute=True):
            quick_watch(self.alice, self.episodes[1])

        later = TvWatchSession.objects.exclude(pk=run.pk).get()
        self.assertTrue(later.ap_object_id)
        self.assertFalse(TvWatchSession.objects.get(pk=run.pk).ap_object_id)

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

    def test_an_answer_removal_rolled_back_sends_nothing(self):
        peer = "https://peer.example/users/bob"
        FediFollower.objects.create(
            actor=self.alice.fediactor,
            remote_actor_id="https://other.example/users/carol",
            inbox="https://other.example/inbox",
            state=FediFollower.ACCEPTED,
        )
        reply = FediReply.objects.create(
            parent_note_id="https://peer.example/notes/1",
            ap_id=f"https://example.com/notes/{self.alice.pk}-answer",
            author_actor_id=self.alice.fediactor.actor_id,
            content_html="<p>Rude</p>",
            published=timezone.now(),
            raw={"to": [peer], "cc": []},
        )

        with (
            patch("fedi.tasks.send_to_actor.delay") as told,
            patch("fedi.tasks.deliver_activity.delay") as fanned,
            patch("moderation.services.local_accounts.decide", side_effect=RuntimeError),
            self.captureOnCommitCallbacks(execute=True),
            self.assertRaises(RuntimeError),
        ):
            entry_remove(by=self.mod, user=self.alice, kind="answer", entry=reply)

        told.assert_not_called()
        fanned.assert_not_called()
        reply.refresh_from_db()
        self.assertIsNone(reply.deleted_at)

    def test_what_is_not_the_members_or_not_there_is_answered_404(self):
        bob = a_member("bob")
        theirs = logged(user=bob, movie=self.film, watched_date=OLD)

        for ref in (f"film:{theirs.pk}", "film:999999", "nonsense:1", "film:x", ""):
            with self.subTest(ref=ref):
                self.assertEqual(self.client.get(self.remove_url(ref)).status_code, 404)
                self.assertEqual(self.remove(ref).status_code, 404)
        self.assertTrue(Watched.all_viewings.filter(pk=theirs.pk).exists())

    def test_an_entry_of_a_member_out_of_reach_is_not_removed(self):
        film = logged(user=self.mod, movie=self.film, watched_date=OLD)

        refused = self.client.post(
            reverse("moderation_local_entry_remove", args=["mod"]), {"entry": f"film:{film.pk}"}
        )

        self.assertEqual(refused.status_code, 403)
        self.assertTrue(Watched.all_viewings.filter(pk=film.pk).exists())

    def test_an_entry_with_nothing_left_to_remove_is_listed_without_a_remove_link(self):
        entry = logged(user=self.alice, movie=self.film, watched_date=OLD)
        self.remove(f"film:{entry.pk}")

        page = self.client.get(self.page())

        self.assertNotContains(page, self.remove_url(f"film:{entry.pk}"))
        self.assertEqual(self.client.get(self.remove_url(f"film:{entry.pk}")).status_code, 404)
        self.assertEqual(self.remove(f"film:{entry.pk}").status_code, 404)
        self.assertEqual(AccountDecision.objects.count(), 1)

    def test_a_review_alone_is_erased_and_its_post_rewritten_everywhere(self):
        entry = logged(
            user=self.alice, movie=self.film, watched_date=OLD, rating=2.0, review="Rude words"
        )
        activity = entry.activity
        review_url = self.remove_url(f"film:{entry.pk}") + "&what=review"
        self.assertContains(self.client.get(self.page()), review_url.replace("&", "&amp;"))

        with patch("fedi.utils.enqueue_fanout") as fanout:
            done = self.remove(f"film:{entry.pk}", what="review", reason="Not here.")

        self.assertRedirects(done, self.page() + "#entries", fetch_redirect_response=False)
        entry.refresh_from_db()
        activity.refresh_from_db()
        self.assertEqual((entry.review, entry.rating), ("", 2.0))
        self.assertEqual(entry.activity_id, activity.pk)
        self.assertEqual(activity.type, "Update")
        self.assertNotIn("Rude words", str(activity.payload))
        fanout.assert_called_once()
        decision = AccountDecision.objects.get()
        self.assertEqual(decision.kind, DecisionKind.REVIEW)
        line = ModerationAction.objects.get(kind=ModerationAction.Kind.REVIEW_REMOVED)
        self.assertEqual(line.data["entry"], {"kind": "film", "title": "Dune"})

    def test_a_review_removal_reaches_whoever_reacted_to_the_post_once(self):
        carol = "https://films.example/users/carol"
        FediRemoteActor.objects.create(id=carol, username="carol", host="films.example")
        # Sent or brought by an import, a post another account liked and was named in.
        for n, backfilled in enumerate((False, True)):
            with self.subTest(backfilled=backfilled):
                entry = logged(
                    user=self.alice,
                    movie=Movie.objects.create(tmdb_id=900 + n, title=f"Film {n}"),
                    watched_date=OLD,
                    rating=2.0,
                    review="Rude words, @carol@films.example",
                )
                FediActivity.objects.filter(pk=entry.activity_id).update(backfilled=backfilled)
                for actor in (carol, "https://peer.example/users/bob"):
                    FediLike.objects.create(
                        parent_note_id=entry.ap_object_id,
                        ap_id=f"{actor}/likes/{n}",
                        actor_id=actor,
                    )

                with patch("fedi.tasks._queue") as queued:
                    self.remove(f"film:{entry.pk}", what="review")

                told = [call.args[2] for call in queued.call_args_list]
                self.assertIn("https://peer.example/users/bob", told)
                self.assertEqual(told.count(carol), 1)

    def test_a_review_that_is_its_whole_post_is_removed_with_the_post(self):
        watch = quick_watch(self.alice, self.episodes[0])
        before = said(watch)
        watch.review = "Rude words"
        watch.save()
        watch_written(watch, was=before, sent=True)
        ref = f"show_viewing:{watch.pk}"

        self.assertEqual(self.client.get(self.remove_url(ref) + "&what=review").status_code, 404)
        self.assertEqual(self.client.get(self.remove_url(ref)).status_code, 200)

    def test_a_viewing_without_a_review_offers_no_review_removal(self):
        entry = logged(user=self.alice, movie=self.film, watched_date=OLD, rating=2.0)
        ref = f"film:{entry.pk}"

        self.assertNotContains(self.client.get(self.page()), "what=review")
        self.assertEqual(self.client.get(self.remove_url(ref) + "&what=review").status_code, 404)
        self.assertEqual(self.remove(ref, what="review").status_code, 404)

    def test_an_episode_graded_in_its_evening_has_its_review_removed(self):
        watch = quick_watch(self.alice, self.episodes[0])
        before = said(watch)
        watch.rating, watch.review = 1.0, "Rude words"
        watch.save()
        watch_written(watch, was=before, sent=True)
        watch.refresh_from_db()
        self.assertIsNotNone(watch.session_id)

        self.remove(f"show_viewing:{watch.pk}", what="review")

        watch.refresh_from_db()
        self.assertEqual((watch.review, watch.rating), ("", 1.0))
        self.assertNotIn("Rude words", str(watch.activity.payload))

    def test_the_page_lists_the_latest_entries_each_with_its_remove_link(self):
        entry = logged(user=self.alice, movie=self.film, watched_date=OLD)

        page = self.client.get(self.page())

        self.assertContains(page, "Dune")
        self.assertContains(page, self.remove_url(f"film:{entry.pk}"))
