"""Appeals: a member contests a decision once, and the moderators answer."""

from datetime import timedelta
from unittest.mock import patch

from django.core.exceptions import PermissionDenied
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone, translation
from django.utils.translation import pgettext

from moderation.models import (
    APPEAL_TEXT_MAX,
    AccountDecision,
    Appeal,
    AppealState,
    Capability,
    DecisionKind,
    ModerationAction,
    StaffMember,
)
from moderation.selectors import waiting_for
from moderation.selectors_appeals import appeal_queue, pending_appeal_count
from moderation.services.appeals import appeal_answer
from moderation.services.local_accounts import entry_remove, member_decide, member_erase
from moderation.services.local_endings import erase_due_suspensions
from moderation.services.log import anonymise_old_actions
from movies.models import Movie
from movies.tests.factories import logged
from notifications.models import Notification
from users.services import erase_account

from .harness import a_member, a_role, staff
from .test_accounts_local import LocalAccountsTestCase

Kind = ModerationAction.Kind


@override_settings(LANGUAGE_CODE="en")
class AppealTestCase(LocalAccountsTestCase):
    def setUp(self):
        super().setUp()
        self.judge = staff("judge", a_role("Appeals", 10, Capability.MANAGE_APPEALS))
        self.client.force_login(self.alice)
        self.standing = reverse("account_standing")

    def decision_about_alice(self, kind=DecisionKind.WARN, **fields):
        return member_decide(by=self.mod, user=self.alice, kind=kind, **fields)

    def appeal_url(self, decision):
        return reverse("account_appeal", args=[decision.pk])

    def appeal(self, decision, text="This is a mistake.", client=None):
        return (client or self.client).post(self.appeal_url(decision), {"text": text})

    def appealed(self, kind=DecisionKind.WARN, **fields) -> Appeal:
        decision = self.decision_about_alice(kind, **fields)
        self.appeal(decision)
        return Appeal.objects.get(decision=decision)

    def answer(self, appeal, action="accept", answer="", by=None):
        self.client.force_login(by or self.judge)
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(
                reverse("moderation_appeal", args=[appeal.pk]),
                {"action": action, "answer": answer},
            )


class MemberAppealTests(AppealTestCase):
    def test_a_member_appeals_a_decision_once(self):
        decision = self.decision_about_alice(reason="Stop.")

        sent = self.appeal(decision, "  I did nothing.  ")

        self.assertRedirects(sent, f"{self.standing}#decision-{decision.pk}")
        appeal = Appeal.objects.get()
        self.assertEqual((appeal.decision, appeal.text), (decision, "I did nothing."))
        self.assertEqual(appeal.state, AppealState.PENDING)
        page = self.client.get(self.standing)
        self.assertContains(page, "Your appeal")
        self.assertContains(page, "I did nothing.")
        self.assertNotContains(page, "Send the appeal")

        again = self.appeal(decision, "Again.", client=self.client)
        self.assertEqual(Appeal.objects.count(), 1)
        self.assertRedirects(
            again, f"{self.standing}#decision-{decision.pk}", fetch_redirect_response=False
        )
        self.assertContains(self.client.get(self.standing), "You already appealed")

    def test_the_form_is_drawn_under_an_appealable_decision_only(self):
        warned = self.decision_about_alice(DecisionKind.WARN)
        self.decision_about_alice(DecisionKind.LIMIT)
        self.decision_about_alice(DecisionKind.LIFT)

        page = self.client.get(self.standing)

        self.assertContains(page, "Send the appeal", count=2)
        self.assertContains(page, self.appeal_url(warned))
        self.assertContains(page, f'maxlength="{APPEAL_TEXT_MAX}"')

    def test_an_appeal_a_month_after_the_decision_is_refused(self):
        decision = self.decision_about_alice()
        AccountDecision.objects.filter(pk=decision.pk).update(
            created_at=timezone.now() - timedelta(days=31)
        )

        self.appeal(decision)

        self.assertFalse(Appeal.objects.exists())
        page = self.client.get(self.standing)
        self.assertContains(page, "The time to appeal this decision has passed.")
        self.assertNotContains(page, "Send the appeal")

    def test_an_appeal_on_the_last_day_is_taken(self):
        decision = self.decision_about_alice()
        AccountDecision.objects.filter(pk=decision.pk).update(
            created_at=timezone.now() - timedelta(days=29, hours=23)
        )

        self.appeal(decision)

        self.assertTrue(Appeal.objects.exists())

    def test_nobody_appeals_the_decision_of_another_member(self):
        decision = self.decision_about_alice()
        self.client.force_login(a_member("bob"))

        self.appeal(decision)

        self.assertFalse(Appeal.objects.exists())
        self.assertContains(
            self.client.get(self.standing), "That decision is not about your account."
        )

    def test_letting_a_member_back_is_not_appealed(self):
        self.decision_about_alice(DecisionKind.LIMIT)
        lifted = self.decision_about_alice(DecisionKind.LIFT)

        self.appeal(lifted)

        self.assertFalse(Appeal.objects.exists())
        self.assertContains(self.client.get(self.standing), "This decision cannot be appealed.")

    def test_a_decision_already_overturned_is_not_appealed_again(self):
        appeal = self.appealed()
        self.answer(appeal, "accept")
        self.client.force_login(self.alice)

        self.appeal(appeal.decision)

        self.assertEqual(Appeal.objects.count(), 1)

    def test_an_empty_or_too_long_appeal_is_refused_with_a_message(self):
        decision = self.decision_about_alice()

        self.appeal(decision, "   ")
        self.appeal(decision, "x" * (APPEAL_TEXT_MAX + 1))

        self.assertFalse(Appeal.objects.exists())
        self.assertContains(self.client.get(self.standing), "Say why this decision is a mistake")

    def test_the_page_wants_a_signed_in_member_and_a_post(self):
        decision = self.decision_about_alice()

        self.assertEqual(self.client.get(self.appeal_url(decision)).status_code, 405)
        self.client.logout()
        self.assertEqual(self.appeal(decision).status_code, 302)
        self.assertFalse(Appeal.objects.exists())

    def test_a_suspended_member_appeals_through_the_page(self):
        decision = self.decision_about_alice(DecisionKind.SUSPEND)

        sent = self.appeal(decision)

        self.assertRedirects(sent, f"{self.standing}#decision-{decision.pk}")
        self.assertTrue(Appeal.objects.exists())
        self.assertContains(self.client.get(self.standing), "Your appeal")

    def test_a_member_leaving_reads_it_on_the_page(self):
        profile = self.alice.userprofile
        profile.restriction = "leaving"
        profile.restriction_ends_at = timezone.now() + timedelta(days=7)
        profile.save()

        page = self.client.get(self.standing)

        self.assertContains(page, "You asked for your account to be erased.")
        self.assertContains(page, "It will be erased on")


class AnswerTests(AppealTestCase):
    def test_accepting_a_warning_only_overturns_it(self):
        appeal = self.appealed(DecisionKind.WARN)

        self.answer(appeal, "accept", "You are right.")

        appeal.refresh_from_db()
        decision = appeal.decision
        decision.refresh_from_db()
        self.assertEqual(appeal.state, AppealState.ACCEPTED)
        self.assertEqual((appeal.answer, appeal.answered_by), ("You are right.", self.judge))
        self.assertEqual(appeal.answered_by_label, "judge")
        self.assertIsNotNone(appeal.answered_at)
        self.assertIsNotNone(decision.overturned_at)
        self.assertEqual(AccountDecision.objects.count(), 1)

    def test_accepting_a_restriction_lifts_it_and_records_why(self):
        for kind, state in (
            (DecisionKind.LIMIT, "limited"),
            (DecisionKind.FREEZE, "frozen"),
            (DecisionKind.SUSPEND, "suspended"),
        ):
            with self.subTest(kind=kind):
                appeal = self.appealed(kind)
                self.assertEqual(self.restriction(), state)

                self.answer(appeal, "accept")

                self.assertEqual(self.restriction(), "")
                appeal.decision.refresh_from_db()
                self.assertIsNotNone(appeal.decision.overturned_at)
                lifted = AccountDecision.objects.filter(kind=DecisionKind.LIFT).latest("pk")
                self.assertEqual(lifted.reason, "Your appeal was accepted.")
                self.assertEqual(lifted.by, self.judge)
                self.client.force_login(self.alice)

    def test_accepting_does_not_lift_what_replaced_the_restriction(self):
        appeal = self.appealed(DecisionKind.LIMIT)
        self.decision_about_alice(DecisionKind.FREEZE)

        self.answer(appeal, "accept")

        self.assertEqual(self.restriction(), "frozen")
        appeal.decision.refresh_from_db()
        self.assertIsNotNone(appeal.decision.overturned_at)
        self.assertFalse(AccountDecision.objects.filter(kind=DecisionKind.LIFT).exists())

    def test_accepting_does_not_lift_the_same_restriction_a_later_decision_set(self):
        first = self.decision_about_alice(DecisionKind.LIMIT)
        self.decision_about_alice(DecisionKind.LIFT)
        self.decision_about_alice(DecisionKind.LIMIT, reason="Again.")
        self.appeal(first)

        self.answer(Appeal.objects.get(decision=first), "accept")

        self.assertEqual(self.restriction(), "limited")
        first.refresh_from_db()
        self.assertIsNotNone(first.overturned_at)
        self.assertEqual(AccountDecision.objects.filter(kind=DecisionKind.LIFT).count(), 1)
        page = self.client.get(reverse("moderation_appeals"))
        self.assertContains(page, "comes from a later decision, and stays.")

    def test_accepting_a_removal_restores_nothing_and_says_so(self):
        film = Movie.objects.create(tmdb_id=1, title="Dune", overview="")
        entry = logged(user=self.alice, movie=film, watched_date=timezone.now(), rating=3.0)
        decision = entry_remove(by=self.mod, user=self.alice, kind="film", entry=entry)
        self.appeal(decision)
        appeal = Appeal.objects.get()

        self.answer(appeal, "accept")

        decision.refresh_from_db()
        self.assertIsNotNone(decision.overturned_at)
        entry.refresh_from_db()
        self.assertEqual((entry.ap_object_id, entry.rating), ("", 3.0))
        self.assertFalse(AccountDecision.objects.filter(kind=DecisionKind.LIFT).exists())
        self.client.force_login(self.alice)
        page = self.client.get(self.standing)
        self.assertContains(page, "you may post it again")
        self.assertContains(page, "Overturned")

    def test_turning_down_keeps_the_decision(self):
        appeal = self.appealed(DecisionKind.LIMIT)

        self.answer(appeal, "reject", "The rules are clear.")

        appeal.refresh_from_db()
        appeal.decision.refresh_from_db()
        self.assertEqual(appeal.state, AppealState.REJECTED)
        self.assertEqual(appeal.answer, "The rules are clear.")
        self.assertIsNone(appeal.decision.overturned_at)
        self.assertEqual(self.restriction(), "limited")
        self.client.force_login(self.alice)
        page = self.client.get(self.standing)
        self.assertContains(page, "The rules are clear.")
        self.assertContains(page, "Turned down")

    def test_turning_down_needs_words_and_accepting_does_not(self):
        appeal = self.appealed()

        refused = self.answer(appeal, "reject", "  ")

        self.assertEqual(refused.status_code, 400)
        self.assertContains(refused, "Say why the decision stands.", status_code=400)
        appeal.refresh_from_db()
        self.assertEqual(appeal.state, AppealState.PENDING)
        accepted = self.answer(appeal, "accept", "")
        self.assertRedirects(accepted, reverse("moderation_appeals"))

    def test_an_appeal_is_answered_once(self):
        appeal = self.appealed()
        self.answer(appeal, "reject", "No.")

        again = self.answer(appeal, "accept")

        self.assertRedirects(again, reverse("moderation_appeals"))
        appeal.refresh_from_db()
        self.assertEqual(appeal.state, AppealState.REJECTED)
        self.assertEqual(self.log(Kind.APPEAL_ACCEPTED).count(), 0)
        self.assertEqual(self.log(Kind.APPEAL_REJECTED).count(), 1)

    def test_the_answer_is_logged_with_the_decision_it_was_about(self):
        appeal = self.appealed(DecisionKind.LIMIT)

        self.answer(appeal, "accept")

        line = self.log(Kind.APPEAL_ACCEPTED).get()
        self.assertEqual(line.by, self.judge)
        self.assertEqual((line.target_ref, line.target_label), (f"user:{self.alice.pk}", "alice"))
        self.assertEqual(line.data, {"decision": appeal.decision_id, "kind": "limit"})

    def test_the_log_page_words_both_answers(self):
        first = self.appealed(DecisionKind.WARN)
        self.answer(first, "accept")
        self.client.force_login(self.alice)
        second = self.appealed(DecisionKind.WARN)
        self.answer(second, "reject", "No.")
        self.client.force_login(self.mod)

        page = self.client.get(reverse("moderation_log"))

        self.assertContains(page, "accepted the appeal of")
        self.assertContains(page, "turned down the appeal of")
        self.assertContains(page, "Against: Warning")

    def test_the_member_is_told_by_notification(self):
        appeal = self.appealed()

        self.answer(appeal, "reject", "No.")

        told = Notification.objects.get(recipient=self.alice, kind=Notification.APPEAL)
        self.assertEqual(told.ap_id, f"moviebuff:appeal:{appeal.pk}")
        self.assertEqual(told.subject_text, "rejected")
        self.assertEqual(told.subject_url, self.standing)


@override_settings(EMAIL_HOST="smtp.example.com")
class AnswerMailTests(AppealTestCase):
    def test_the_member_is_mailed_the_answer(self):
        self.alice.email = "alice@example.org"
        self.alice.save()
        appeal = self.appealed(DecisionKind.LIMIT)

        with patch("moviebuff.tasks.send_mail.apply_async") as queued:
            self.answer(appeal, "reject", "The rules are clear.")

        to, subject, body, purpose = queued.call_args.kwargs["args"]
        self.assertEqual(to, "alice@example.org")
        self.assertIn("turned down", subject)
        self.assertIn("The rules are clear.", body)
        self.assertIn(self.standing, body)
        self.assertEqual(purpose, "appeal.rejected")

    def test_an_accepted_appeal_is_mailed_as_such(self):
        self.alice.email = "alice@example.org"
        self.alice.save()
        appeal = self.appealed(DecisionKind.WARN)

        with patch("moviebuff.tasks.send_mail.apply_async") as queued:
            self.answer(appeal, "accept")

        to, subject, body, purpose = queued.call_args.kwargs["args"]
        self.assertIn("accepted", subject)
        self.assertIn("no longer counts against you", body)
        self.assertEqual(purpose, "appeal.accepted")

    def test_a_restriction_a_later_decision_set_is_said_to_stay(self):
        self.alice.email = "alice@example.org"
        self.alice.save()
        first = self.decision_about_alice(DecisionKind.LIMIT)
        self.decision_about_alice(DecisionKind.FREEZE)
        self.appeal(first)

        with patch("moviebuff.tasks.send_mail.apply_async") as queued:
            self.answer(Appeal.objects.get(decision=first), "accept")

        body = queued.call_args.kwargs["args"][2]
        self.assertIn("comes from a later decision", body)
        self.assertEqual(self.restriction(), "frozen")

    def test_no_address_no_mail(self):
        appeal = self.appealed()

        with patch("moviebuff.tasks.send_mail.apply_async") as queued:
            self.answer(appeal, "accept")

        queued.assert_not_called()


class StaffAccessTests(AppealTestCase):
    def test_a_stranger_is_answered_404(self):
        appeal = self.appealed()
        self.client.force_login(a_member("bob"))

        for url in (reverse("moderation_appeals"), reverse("moderation_appeal", args=[appeal.pk])):
            self.assertEqual(self.client.get(url).status_code, 404)

    def test_staff_without_the_capability_is_answered_403(self):
        appeal = self.appealed()
        self.client.force_login(self.mod)

        for url in (reverse("moderation_appeals"), reverse("moderation_appeal", args=[appeal.pk])):
            self.assertEqual(self.client.get(url).status_code, 403)

    def test_an_unknown_appeal_is_answered_404(self):
        self.client.force_login(self.judge)

        self.assertEqual(self.client.get(reverse("moderation_appeal", args=[999])).status_code, 404)

    def test_the_tab_is_there_for_whoever_answers_appeals(self):
        self.client.force_login(self.judge)

        page = self.client.get(reverse("moderation_appeals"))

        self.assertContains(page, reverse("moderation_appeals"))
        self.assertContains(page, "No appeal is waiting.")

    def test_nobody_answers_an_appeal_against_their_own_decision(self):
        decider = staff(
            "decider", a_role("Both", 10, Capability.MANAGE_USERS, Capability.MANAGE_APPEALS)
        )
        decision = member_decide(by=decider, user=self.alice, kind=DecisionKind.WARN)
        self.appeal(decision)
        appeal = Appeal.objects.get()
        self.client.force_login(decider)

        page = self.client.get(reverse("moderation_appeal", args=[appeal.pk]))
        posted = self.answer(appeal, "accept", by=decider)

        self.assertContains(page, "You cannot answer this appeal")
        self.assertNotContains(page, 'value="accept"')
        self.assertEqual(posted.status_code, 403)
        appeal.refresh_from_db()
        self.assertEqual(appeal.state, AppealState.PENDING)
        with self.assertRaises(PermissionDenied):
            appeal_answer(by=decider, appeal=appeal, accept=True)

    def test_nobody_answers_an_appeal_about_themselves(self):
        appeal = self.appealed()
        # The member is on the appeals staff too, and still cannot answer their own appeal.
        StaffMember.objects.create(
            user=self.alice, role=a_role("Mine", 5, Capability.MANAGE_APPEALS)
        )

        self.assertEqual(self.answer(appeal, "accept", by=self.alice).status_code, 403)

    def test_nobody_answers_an_appeal_about_somebody_of_their_rank_or_above(self):
        appeal = self.appealed()
        StaffMember.objects.create(
            user=self.alice, role=a_role("Above", 20, Capability.MANAGE_USERS)
        )

        self.assertEqual(self.answer(appeal, "accept").status_code, 403)
        appeal.refresh_from_db()
        self.assertEqual(appeal.state, AppealState.PENDING)

    def test_the_queue_lists_the_waiting_oldest_first_or_newest_and_the_answered_apart(self):
        first = self.appealed(DecisionKind.WARN, reason="One")
        self.client.force_login(self.alice)
        second = self.appealed(DecisionKind.LIMIT, reason="Two")
        Appeal.objects.filter(pk=first.pk).update(created_at=timezone.now() - timedelta(days=2))
        self.answer(second, "reject", "No.")
        self.client.force_login(self.alice)
        third = self.appealed(DecisionKind.FREEZE)
        self.client.force_login(self.judge)

        waiting = self.client.get(reverse("moderation_appeals")).content.decode()
        answered = self.client.get(
            reverse("moderation_appeals") + "?state=answered"
        ).content.decode()

        self.assertLess(
            waiting.index(reverse("moderation_appeal", args=[first.pk])),
            waiting.index(reverse("moderation_appeal", args=[third.pk])),
        )
        self.assertNotIn(reverse("moderation_appeal", args=[second.pk]), waiting)
        self.assertIn(reverse("moderation_appeal", args=[second.pk]), answered)

        newest = self.client.get(reverse("moderation_appeals"), {"sort": "newest"})
        unknown = self.client.get(reverse("moderation_appeals"), {"sort": "nonsense"})
        self.assertEqual(list(newest.context["rows"]), [third, first])
        self.assertEqual(list(unknown.context["rows"]), [first, third])
        self.assertContains(newest, '<option value="newest" selected>')

    def test_the_appeal_page_shows_the_decision_and_what_the_member_wrote(self):
        decision = self.decision_about_alice(
            DecisionKind.WARN, reason="Spoilers.", rules=[self.rule]
        )
        self.appeal(decision, "It was in a spoiler tag.")
        appeal = Appeal.objects.get()
        self.client.force_login(self.judge)

        page = self.client.get(reverse("moderation_appeal", args=[appeal.pk]))

        self.assertContains(page, "Spoilers.")
        self.assertContains(page, "Be kind")
        self.assertContains(page, "@mod")
        self.assertContains(page, "It was in a spoiler tag.")
        self.assertContains(page, 'value="accept"')


class WaitingTests(AppealTestCase):
    def test_pending_appeals_are_counted_for_whoever_answers_them(self):
        self.appealed()
        self.client.force_login(self.alice)
        done = self.appealed(DecisionKind.LIMIT)
        self.answer(done, "reject", "No.")

        queues = {queue["key"]: queue["count"] for queue in waiting_for(self.judge)}
        self.assertEqual(queues["appeals"], 1)
        self.assertNotIn("appeals", {queue["key"] for queue in waiting_for(self.mod)})

    def test_the_waiting_page_links_the_queue(self):
        self.appealed()
        watcher = staff(
            "watcher", a_role("Watchers", 10, Capability.VIEW_DASHBOARD, Capability.MANAGE_APPEALS)
        )
        self.client.force_login(watcher)

        page = self.client.get(reverse("moderation_home"))

        self.assertContains(page, "appeal to answer")
        self.assertContains(page, reverse("moderation_appeals"))


class ErasedMemberTests(AppealTestCase):
    def test_erasing_a_suspended_member_by_hand_deletes_the_appeal_still_waiting(self):
        answered = self.appealed(DecisionKind.WARN)
        self.answer(answered, "reject", "No.")
        self.client.force_login(self.alice)
        waiting = self.appealed(DecisionKind.SUSPEND)

        with self.captureOnCommitCallbacks(execute=True):
            member_erase(by=self.mod, user=self.alice)

        self.assertFalse(Appeal.objects.filter(pk=waiting.pk).exists())
        self.assertTrue(Appeal.objects.filter(pk=answered.pk).exists())
        self.assertEqual(pending_appeal_count(), 0)

    def test_the_sweep_that_erases_a_suspended_member_deletes_it_too(self):
        waiting = self.appealed(DecisionKind.SUSPEND)
        self.alice.userprofile.refresh_from_db()
        ends_at = self.alice.userprofile.restriction_ends_at

        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(erase_due_suspensions(now=ends_at), 1)

        self.assertFalse(Appeal.objects.filter(pk=waiting.pk).exists())

    def test_one_left_by_an_erasure_made_elsewhere_is_not_waiting(self):
        waiting = self.appealed(DecisionKind.WARN)

        with self.captureOnCommitCallbacks(execute=True):
            erase_account(self.alice)

        self.assertEqual(Appeal.objects.get(pk=waiting.pk).state, AppealState.PENDING)
        self.assertEqual(pending_appeal_count(), 0)
        self.assertNotIn(waiting, appeal_queue("pending"))


class StateWordsTests(AppealTestCase):
    def test_an_appeals_state_has_words_of_its_own(self):
        with translation.override("fr"):
            for state, words in (
                (AppealState.PENDING, "Waiting"),
                (AppealState.ACCEPTED, "Accepted"),
                (AppealState.REJECTED, "Turned down"),
            ):
                self.assertEqual(str(state.label), pgettext("appeal state", words))


class RetentionTests(AppealTestCase):
    def test_an_old_decision_forgets_what_its_appeal_said_and_was_answered(self):
        appeal = self.appealed()
        self.answer(appeal, "reject", "No.")
        far = timezone.now() + timedelta(days=3 * 365 + 1)

        anonymise_old_actions(now=far)

        appeal.refresh_from_db()
        self.assertEqual((appeal.text, appeal.answer, appeal.answered_by_label), ("", "", ""))
        self.assertIsNone(appeal.answered_by)
        self.assertEqual(appeal.state, AppealState.REJECTED)
        self.assertEqual(anonymise_old_actions(now=far), 0)

    def test_a_recent_appeal_is_kept(self):
        appeal = self.appealed()

        anonymise_old_actions()

        appeal.refresh_from_db()
        self.assertEqual(appeal.text, "This is a mistake.")
