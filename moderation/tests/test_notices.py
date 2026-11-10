"""The public notice form: anybody pointing at what they believe illegal, and what they are told."""

import uuid
from unittest.mock import patch

from django.core import mail
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from fedi.models import (
    FediReaction,
    FediRemoteActivity,
    FediRemoteActor,
    FediReply,
    FediReport,
    ReportOrigin,
    ReportOutcome,
)
from fedi.services.reactions import put_reaction
from moderation.models import Capability, Notice
from moderation.services.reports import report_close, report_reopen
from moderation.views.notices import NOTICES_PER_HOUR, TRIES_PER_HOUR
from notifications.tests.harness import a_member, a_post

from .harness import a_role, staff

CAROL = "https://peer.example/users/carol"


def a_peer_post(author=CAROL):
    note_id = f"https://peer.example/notes/{uuid.uuid4()}"
    held = FediRemoteActivity.objects.create(
        remote_actor_id=author,
        ap_id=f"https://peer.example/act/{uuid.uuid4()}",
        type="Create",
        object_id=note_id,
        payload={
            "type": "Create",
            "actor": author,
            "object": {
                "id": note_id,
                "type": "Note",
                "attributedTo": author,
                "content": "<p>Bad</p>",
                "to": ["https://www.w3.org/ns/activitystreams#Public"],
            },
        },
        audience="public",
    )
    return note_id, held


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class NoticeFormTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.alice = a_member("alice")
        FediRemoteActor.objects.create(id=CAROL, username="carol", host="peer.example")

    def send(self, **fields):
        data = {
            "category": "illegal",
            "explanation": "It is defamatory.",
            "name": "Ann Example",
            "email": "ann@example.org",
            "good_faith": "on",
            **fields,
        }
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(reverse("about_report"), data)

    def test_anybody_reports_a_post_and_is_sent_to_its_private_page(self):
        note_id = a_post(self.alice)

        answer = self.send(locations=note_id)

        report = FediReport.objects.get()
        notice = Notice.objects.get()
        self.assertRedirects(answer, reverse("about_report_status", args=[notice.token]))
        self.assertEqual(report.origin, ReportOrigin.NOTICE)
        self.assertEqual(report.account, self.alice.fediactor.actor_id)
        self.assertEqual(report.posts, [note_id])
        self.assertIsNone(report.reporter)
        self.assertEqual(notice.name, "Ann Example")

    def test_a_page_of_this_server_or_a_peer_s_post_held_here_is_found(self):
        _note_id, held = a_peer_post()

        for address in (
            f"https://example.com{reverse('remote_note', args=[held.pk])}",
            f"https://example.com/users/{self.alice.username}/",
            f"https://example.com{reverse('remote_profile', args=['peer.example', 'carol'])}",
        ):
            with self.subTest(address=address):
                cache.clear()
                self.assertEqual(self.send(locations=address).status_code, 302)

    def test_an_address_nothing_here_is_at_is_refused_and_said_so(self):
        answer = self.send(locations="https://nowhere.example/notes/1")

        self.assertEqual(answer.status_code, 400)
        self.assertContains(answer, "Nothing on this server is at", status_code=400)
        self.assertFalse(FediReport.objects.exists())

    def test_one_notice_is_about_one_account(self):
        note_id, _held = a_peer_post()

        answer = self.send(locations=f"{a_post(self.alice)}\n{note_id}")

        self.assertContains(answer, "Send one notice per account", status_code=400)

    def test_a_name_and_an_address_are_asked_unless_it_shows_a_child_abused(self):
        note_id = a_post(self.alice)

        refused = self.send(locations=note_id, name="", email="")
        kept = self.send(locations=note_id, name="", email="", child_abuse="on")

        self.assertEqual(refused.status_code, 400)
        self.assertEqual(kept.status_code, 302)
        self.assertTrue(Notice.objects.get().child_abuse)

    def test_good_faith_must_be_declared(self):
        answer = self.send(locations=a_post(self.alice), good_faith="")

        self.assertEqual(answer.status_code, 400)
        self.assertFalse(FediReport.objects.exists())

    def test_a_robot_filling_every_field_is_thanked_and_nothing_is_kept(self):
        answer = self.send(locations=a_post(self.alice), website="https://spam.example")

        self.assertEqual(answer.status_code, 200)
        self.assertFalse(FediReport.objects.exists())

    def test_a_flood_of_notices_from_one_address_is_turned_away(self):
        note_id = a_post(self.alice)
        for _ in range(NOTICES_PER_HOUR):
            self.send(locations=note_id)

        answer = self.send(locations=note_id)

        self.assertEqual(answer.status_code, 429)
        self.assertEqual(FediReport.objects.count(), NOTICES_PER_HOUR)

    @override_settings(EMAIL_HOST="")
    def test_without_e_mail_the_sender_still_reads_where_it_stands(self):
        self.send(locations=a_post(self.alice))

        notice = Notice.objects.get()
        page = self.client.get(reverse("about_report_status", args=[notice.token]))
        self.assertEqual(mail.outbox, [])
        self.assertIsNone(notice.receipt_sent_at)
        self.assertContains(page, "have not decided yet")
        self.assertEqual(page["Referrer-Policy"], "no-referrer")

    @override_settings(EMAIL_HOST="smtp.example.org")
    def test_with_e_mail_the_sender_is_told_it_came_and_what_was_decided(self):
        self.send(locations=a_post(self.alice))
        notice = Notice.objects.get()
        handler = staff("handler", a_role("Handlers", 10, Capability.MANAGE_REPORTS))

        with self.captureOnCommitCallbacks(execute=True):
            report_close(by=handler, report=notice.report, outcome=ReportOutcome.NO_VIOLATION)

        received, decided = mail.outbox
        self.assertEqual(received.to, ["ann@example.org"])
        self.assertIn(reverse("about_report_status", args=[notice.token]), received.body)
        self.assertIn("found that it breaks neither", decided.body)
        self.assertIn("without automated means", decided.body)
        page = self.client.get(reverse("about_report_status", args=[notice.token]))
        self.assertContains(page, "found that it breaks neither")

    @override_settings(EMAIL_HOST="smtp.example.org")
    def test_the_sender_is_written_to_in_the_language_they_read_the_form_in(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(
                reverse("about_report"),
                {
                    "locations": a_post(self.alice),
                    "category": "illegal",
                    "explanation": "Diffamatoire.",
                    "name": "Anne",
                    "email": "anne@example.org",
                    "good_faith": "on",
                },
                HTTP_ACCEPT_LANGUAGE="fr",
            )

        self.assertEqual(Notice.objects.get().language, "fr")
        self.assertIn("ont bien reçu", mail.outbox[0].body)
        self.assertNotIn("received your notice", mail.outbox[0].body)

    @override_settings(EMAIL_HOST="smtp.example.org")
    def test_the_receipt_never_repeats_what_was_typed_only_what_was_found(self):
        note_id = a_post(self.alice)

        self.send(locations=f"{note_id}?msg=click-https://evil.example")

        body = mail.outbox[0].body
        self.assertNotIn("evil.example", body)
        self.assertIn(note_id, body)

    def test_an_answer_anchor_counts_only_on_this_server_s_pages(self):
        answer = FediReply.objects.create(
            parent_note_id="https://peer.example/notes/x",
            ap_id="https://peer.example/notes/answer",
            author_actor_id=CAROL,
            published=timezone.now(),
            audience="public",
        )

        elsewhere = self.send(locations=f"https://evil.example/reset#reply-{answer.pk}")
        here = self.send(locations=f"https://example.com/posts/1#reply-{answer.pk}")

        self.assertEqual(elsewhere.status_code, 400)
        self.assertEqual(here.status_code, 302)
        self.assertEqual(FediReport.objects.get().posts, [answer.ap_id])

    def test_a_deleted_answer_s_anchor_names_nothing(self):
        answer = FediReply.objects.create(
            parent_note_id="https://peer.example/notes/x",
            ap_id="https://peer.example/notes/answer",
            author_actor_id=CAROL,
            published=timezone.now(),
            audience="public",
            deleted_at=timezone.now(),
        )

        answer_page = f"{a_post(self.alice)}#reply-{answer.pk}"

        self.assertEqual(self.send(locations=answer_page).status_code, 400)

    def test_what_only_followers_may_read_is_not_found_by_the_public_form(self):
        kept = a_post(self.alice, visibility="followers")

        answer = self.send(locations=kept)

        self.assertContains(answer, "Nothing on this server is at", status_code=400)
        self.assertFalse(FediReport.objects.exists())

    def test_every_try_counts_against_an_address_refused_or_not(self):
        for _ in range(TRIES_PER_HOUR):
            self.send(locations="https://nowhere.example/notes/1")

        answer = self.send(locations=a_post(self.alice))

        self.assertEqual(answer.status_code, 429)

    @override_settings(EMAIL_HOST="smtp.example.org")
    def test_the_staff_page_says_e_mailed_only_once_the_mail_server_took_it(self):
        with patch("moviebuff.tasks.mail.send_mail", side_effect=TimeoutError):
            self.send(locations=a_post(self.alice))

        self.assertIsNone(Notice.objects.get().receipt_sent_at)
        self.send(locations=a_post(self.alice))
        self.assertIsNotNone(Notice.objects.order_by("pk").last().receipt_sent_at)

    def test_a_peer_s_post_is_found_by_the_page_its_server_shows(self):
        _note_id, held = a_peer_post()
        held.payload["object"]["url"] = "https://peer.example/@carol/123"
        held.save()

        self.assertEqual(self.send(locations="https://peer.example/@carol/123").status_code, 302)

    def test_a_boost_s_address_reports_nobody_for_somebody_else_s_post(self):
        note_id = a_post(self.alice)
        bob = a_member("bob")
        with patch("fedi.tasks.send_to_actor.delay"), self.captureOnCommitCallbacks(execute=True):
            boost = put_reaction(bob.fediactor, FediReaction.ANNOUNCE, note_id)

        self.assertEqual(self.send(locations=boost.activity.ap_id).status_code, 400)

    def test_an_address_too_long_to_keep_is_refused_next_to_its_field(self):
        answer = self.send(locations=a_post(self.alice), email=f"{'a' * 250}@example.org")

        self.assertEqual(answer.status_code, 400)
        self.assertIn("email", answer.context["form"].errors)

    @override_settings(EMAIL_HOST="smtp.example.org")
    def test_reopening_forgets_that_the_decision_was_e_mailed(self):
        self.send(locations=a_post(self.alice))
        notice = Notice.objects.get()
        handler = staff("handler", a_role("Handlers", 10, Capability.MANAGE_REPORTS))
        with self.captureOnCommitCallbacks(execute=True):
            report_close(by=handler, report=notice.report, outcome=ReportOutcome.NO_VIOLATION)
        notice.refresh_from_db()
        self.assertIsNotNone(notice.decision_sent_at)

        report_reopen(by=handler, report=notice.report)

        notice.refresh_from_db()
        self.assertIsNone(notice.decision_sent_at)

    def test_an_unknown_private_address_shows_nothing(self):
        self.assertEqual(
            self.client.get(reverse("about_report_status", args=["nope"])).status_code, 404
        )

    def test_the_form_is_linked_from_every_page(self):
        page = self.client.get(reverse("search"))

        self.assertContains(page, f'href="{reverse("about_report")}"')
