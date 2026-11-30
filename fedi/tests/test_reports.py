"""Reporting an account or a post: our moderators' queue, and the Flag both ways."""

import json
import uuid
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth.models import Permission
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from fedi.models import (
    FediActivity,
    FediInboxActivity,
    FediInstanceActor,
    FediReaction,
    FediRemoteActivity,
    FediRemoteActor,
    FediReply,
    FediReport,
    FediReportedPost,
    ForwardState,
    ReportCategory,
    ReportOrigin,
)
from fedi.services.addressing import recipients
from fedi.services.reactions import put_reaction
from fedi.services.reports import file_report, pass_on, take_report
from fedi.tasks import report_passed_on, send_to_actor
from fedi.tests.fakes import A_SIGNATURE
from fedi.tests.test_peer_links import HOSTILE
from fedi.views import shared_inbox
from notifications.tests.harness import AP_CT, a_member, a_peer, a_post, deliver

CAROL = "https://peer.example/users/carol"
PEER_SERVER = "https://peer.example/actor"
NO_ADDRESS = ("https://[", {"a": 1}, {"id": 5})


def a_peer_post(author=CAROL, *, note_id=None):
    note_id = note_id or f"https://peer.example/notes/{uuid.uuid4()}"
    activity_id = f"https://peer.example/act/{uuid.uuid4()}"
    FediRemoteActivity.objects.create(
        remote_actor_id=author,
        ap_id=activity_id,
        type="Create",
        object_id=note_id,
        payload={
            "id": activity_id,
            "type": "Create",
            "actor": author,
            "object": {
                "id": note_id,
                "type": "Note",
                "attributedTo": author,
                "content": "…",
                "to": ["https://www.w3.org/ns/activitystreams#Public"],
            },
        },
        audience="public",
    )
    return note_id


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class FilingAReportTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.alice = a_member("alice")
        FediRemoteActor.objects.create(
            id=CAROL,
            username="carol",
            host="peer.example",
            display_name="Carol",
            summary="<p>Hi <script>x</script></p>",
        )

    def sent(self, sending):
        return sending.call_args.kwargs["args"]

    def test_a_report_passed_on_is_signed_by_the_server_and_names_nobody_here(self):
        note_id = a_peer_post()

        with (
            patch("fedi.tasks.send_to_actor.apply_async") as sending,
            self.captureOnCommitCallbacks(execute=True),
        ):
            report = file_report(
                reporter=self.alice,
                account=CAROL,
                posts=[note_id],
                comment="Spam.",
                forward=True,
                category=ReportCategory.SPAM,
            )

        sender, target, payload = self.sent(sending)
        self.assertIsNone(sender)
        self.assertEqual(target, CAROL)
        self.assertEqual(payload["type"], "Flag")
        self.assertEqual(payload["actor"], FediInstanceActor.current().actor_id)
        self.assertEqual(payload["object"], [CAROL, note_id])
        self.assertEqual(payload["content"], "Spam.")
        self.assertEqual(payload["id"], report.ap_id)
        self.assertNotIn("alice", json.dumps(payload))
        self.assertNotIn("spam", json.dumps(payload).lower().replace("spam.", ""))
        self.assertEqual(report.forward, ForwardState.PENDING)

    def test_a_report_kept_here_sends_nothing(self):
        with (
            patch("fedi.tasks.send_to_actor.apply_async") as sending,
            self.captureOnCommitCallbacks(execute=True),
        ):
            report = file_report(reporter=self.alice, account=CAROL)

        sending.assert_not_called()
        self.assertEqual(report.forward, ForwardState.NOT_ASKED)

    def test_an_account_of_this_server_has_nowhere_else_to_be_reported(self):
        bob = a_member("bob")

        with (
            patch("fedi.tasks.send_to_actor.apply_async") as sending,
            self.captureOnCommitCallbacks(execute=True),
        ):
            report = file_report(reporter=self.alice, account=bob.fediactor.actor_id, forward=True)

        sending.assert_not_called()
        self.assertEqual(report.forward, ForwardState.NOT_ASKED)

    def test_with_no_member_the_delivery_is_signed_as_the_server(self):
        with (
            patch("fedi.tasks.fetch_actor", return_value=a_peer(CAROL)),
            patch("fedi.tasks.post_activity") as posted,
        ):
            posted.return_value.status_code = 202
            self.assertTrue(send_to_actor.run(None, CAROL, {"type": "Flag"}))

        signer, inbox, _payload = posted.call_args.args
        self.assertIsInstance(signer, FediInstanceActor)
        self.assertEqual(inbox, f"{CAROL}/inbox")

    def test_whether_the_peer_took_it_is_written_on_the_report(self):
        report = file_report(reporter=self.alice, account=CAROL)

        with (
            patch("fedi.tasks.fetch_actor", return_value=a_peer(CAROL)),
            patch("fedi.tasks.post_activity") as posted,
            self.captureOnCommitCallbacks(execute=True),
        ):
            posted.return_value.status_code = 202
            self.assertTrue(pass_on(report))

        report.refresh_from_db()
        self.assertEqual(report.forward, ForwardState.SENT)

    def test_a_report_the_peer_never_took_says_so_and_may_be_tried_again(self):
        report = FediReport.objects.get(pk=file_report(reporter=self.alice, account=CAROL).pk)
        FediReport.objects.filter(pk=report.pk).update(forward=ForwardState.PENDING)

        report_passed_on.run(False, report.pk)

        report.refresh_from_db()
        self.assertEqual(report.forward, ForwardState.FAILED)
        with patch("fedi.tasks.send_to_actor.apply_async"):
            self.assertTrue(pass_on(report))

    def test_a_report_on_its_way_or_delivered_is_never_sent_twice(self):
        report = file_report(reporter=self.alice, account=CAROL)

        with (
            patch("fedi.tasks.send_to_actor.apply_async") as sending,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.assertTrue(pass_on(report))
            self.assertFalse(pass_on(FediReport.objects.get(pk=report.pk)))
            FediReport.objects.filter(pk=report.pk).update(forward=ForwardState.SENT)
            self.assertFalse(pass_on(FediReport.objects.get(pk=report.pk)))

        self.assertEqual(sending.call_count, 1)

    def test_a_report_sent_on_later_carries_the_words_only_if_their_writer_asked(self):
        kept_here = file_report(reporter=self.alice, account=CAROL, comment="I am Dora, his ex")
        asked = file_report(reporter=self.alice, account=CAROL, comment="Spam", forward=True)

        with (
            patch("fedi.tasks.send_to_actor.apply_async") as sending,
            self.captureOnCommitCallbacks(execute=True),
        ):
            pass_on(kept_here)

        self.assertEqual(self.sent(sending)[2]["content"], "")
        self.assertTrue(asked.comment_shared)
        self.assertFalse(kept_here.comment_shared)

    def test_a_delivery_that_raised_is_written_down_as_failed(self):
        report = file_report(reporter=self.alice, account=CAROL)

        with (
            patch("fedi.tasks.send_to_actor.apply_async") as sending,
            self.captureOnCommitCallbacks(execute=True),
        ):
            pass_on(report)
        errback = sending.call_args.kwargs["link_error"]
        errback.apply(args=[None, RuntimeError("boom"), None])

        report.refresh_from_db()
        self.assertEqual(report.forward, ForwardState.FAILED)

    def test_a_report_that_never_heard_back_may_be_sent_again_a_day_later(self):
        report = file_report(reporter=self.alice, account=CAROL)
        with patch("fedi.tasks.send_to_actor.apply_async"):
            pass_on(report)
            self.assertFalse(pass_on(FediReport.objects.get(pk=report.pk)))
            FediReport.objects.filter(pk=report.pk).update(
                forward_asked_at=timezone.now() - timedelta(days=2)
            )
            self.assertTrue(pass_on(FediReport.objects.get(pk=report.pk)))

    def test_what_the_posts_said_is_kept_even_when_only_followers_could_read_them(self):
        note_id = a_peer_post()
        row = FediRemoteActivity.objects.get(object_id=note_id)
        row.payload["to"] = [f"{CAROL}/followers"]
        row.payload["object"].update(
            to=[f"{CAROL}/followers"],
            content="<p>Nasty <script>alert(1)</script>words</p>",
            summary="CW",
            published="2026-10-01T10:00:00Z",
            attachment=[{"type": "Image", "url": "https://peer.example/a.png", "name": "pic"}],
        )
        row.save()

        report = file_report(reporter=self.alice, account=CAROL, posts=[note_id])
        row.delete()

        copy = FediReportedPost.objects.get(report=report)
        self.assertEqual(copy.note_id, note_id)
        self.assertIn("Nasty", copy.content)
        self.assertNotIn("<script>", copy.content)
        self.assertEqual(copy.summary, "CW")
        self.assertEqual(copy.reach, "followers")
        self.assertEqual(
            copy.media, [{"url": "https://peer.example/a.png", "type": "Image", "name": "pic"}]
        )
        self.assertIsNotNone(copy.published)

    def test_the_account_is_kept_as_it_showed_itself(self):
        report = file_report(reporter=self.alice, account=CAROL)

        self.assertEqual(report.account_copy["name"], "Carol")
        self.assertEqual(report.account_copy["handle"], "@carol@peer.example")
        self.assertNotIn("<script>", report.account_copy["summary"])

    def test_the_account_s_addresses_are_kept_only_if_a_browser_opens_them_as_pages(self):
        for address in HOSTILE:
            with self.subTest(address=address):
                FediRemoteActor.objects.filter(id=CAROL).update(
                    avatar_url=address, profile_url=address
                )

                copy = file_report(reporter=self.alice, account=CAROL).account_copy

                self.assertEqual((copy["avatar"], copy["url"]), ("", ""))

    def test_a_post_s_addresses_are_kept_only_if_a_browser_opens_them_as_pages(self):
        note_id = a_peer_post()
        row = FediRemoteActivity.objects.get(object_id=note_id)
        for address in (*HOSTILE, "https://", "https:///no-host", "https://[broken"):
            with self.subTest(address=address):
                row.payload["object"].update(
                    url=address, attachment=[{"type": "Image", "url": address, "name": "pic"}]
                )
                row.save()

                report = file_report(reporter=self.alice, account=CAROL, posts=[note_id])

                copy = FediReportedPost.objects.get(report=report)
                self.assertEqual(copy.url, note_id)
                self.assertEqual(copy.media, [])

    def test_a_post_this_server_never_held_is_named_as_missing(self):
        report = file_report(
            reporter=self.alice, account=CAROL, posts=["https://peer.example/notes/gone"]
        )

        self.assertTrue(FediReportedPost.objects.get(report=report).missing)

    def test_rules_are_kept_only_for_a_report_of_a_broken_rule(self):
        rules = [{"id": 1, "text": "Be kind"}]

        kept = file_report(
            reporter=self.alice, account=CAROL, category=ReportCategory.VIOLATION, rules=rules
        )
        dropped = file_report(
            reporter=self.alice, account=CAROL, category=ReportCategory.SPAM, rules=rules
        )

        self.assertEqual(kept.rules, rules)
        self.assertEqual(dropped.rules, [])


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class AFlagFromAnotherServerTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.alice = a_member("alice")
        cls.server = {**a_peer(PEER_SERVER), "type": "Application"}

    def flag(self, *objects, flag_id="https://peer.example/flags/1"):
        return {
            "id": flag_id,
            "type": "Flag",
            "actor": PEER_SERVER,
            "content": "<p>Harassing <b>people</b></p>",
            "object": list(objects),
        }

    def test_a_flag_about_one_of_ours_lands_in_the_queue_once(self):
        note_id = a_post(self.alice)
        flag = self.flag(self.alice.fediactor.actor_id, note_id)

        deliver(flag, to="alice", signed_by=self.server)
        deliver(flag, to="alice", signed_by=self.server)

        report = FediReport.objects.get()
        self.assertEqual(report.account, self.alice.fediactor.actor_id)
        self.assertEqual(report.posts, [note_id])
        self.assertEqual(report.sent_by, PEER_SERVER)
        self.assertEqual(report.comment, "Harassing people")
        self.assertIsNone(report.reporter)

    def test_a_flag_naming_only_a_post_reports_its_author(self):
        note_id = a_post(self.alice)

        deliver(self.flag(note_id), to="alice", signed_by=self.server)

        self.assertEqual(FediReport.objects.get().account, self.alice.fediactor.actor_id)

    def test_a_flag_naming_what_is_no_address_is_refused_once(self):
        for number, shape in enumerate(NO_ADDRESS):
            with self.subTest(shape=shape):
                flag = self.flag(shape, flag_id=f"https://peer.example/flags/{number}")

                deliver(flag, to="alice", signed_by=self.server)

                received = FediInboxActivity.objects.latest("pk")
                self.assertEqual(received.status, FediInboxActivity.PROCESSED)
                self.assertEqual(received.retry_count, 0)
                self.assertFalse(FediReport.objects.exists())

    def test_what_is_no_address_takes_nothing_from_the_address_beside_it(self):
        note_id = a_post(self.alice)

        deliver(self.flag(*NO_ADDRESS, note_id), to="alice", signed_by=self.server)

        report = FediReport.objects.get()
        self.assertEqual(report.account, self.alice.fediactor.actor_id)
        self.assertEqual(report.posts, [note_id])

    def test_a_flag_naming_a_boosted_post_reports_its_author_not_who_boosted_it(self):
        note_id = a_post(self.alice)
        bob = a_member("bob")
        with patch("fedi.tasks.send_to_actor.delay"), self.captureOnCommitCallbacks(execute=True):
            boost = put_reaction(bob.fediactor, FediReaction.ANNOUNCE, note_id)

        deliver(self.flag(note_id), to="alice", signed_by=self.server)
        deliver(
            self.flag(boost.activity.ap_id, flag_id="https://peer.example/flags/2"),
            to="bob",
            signed_by=self.server,
        )

        report = FediReport.objects.get()
        self.assertEqual(report.account, self.alice.fediactor.actor_id)
        self.assertEqual(report.posts, [note_id])

    def test_the_words_of_a_flag_in_plain_text_are_kept_as_written(self):
        flag = {**self.flag(self.alice.fediactor.actor_id), "content": "Tom & Jerry <3"}

        deliver(flag, to="alice", signed_by=self.server)

        self.assertEqual(FediReport.objects.get().comment, "Tom & Jerry <3")

    def answer_from_carol(self, *, under, above=None, number=1):
        return FediReply.objects.create(
            parent=FediActivity.objects.filter(object_id=under, type="Create").first(),
            parent_note_id=under,
            parent_reply=above,
            ap_id=f"{CAROL}/notes/answer-{number}",
            author_actor_id=CAROL,
            published=timezone.now(),
            audience="public",
        )

    def test_a_flag_passed_on_about_a_peer_s_answer_to_one_of_ours_is_kept(self):
        answer = self.answer_from_carol(under=a_post(self.alice))
        flag = self.flag(CAROL, answer.ap_id)

        self.assertEqual(recipients(flag), {"alice"})
        deliver(flag, to="alice", signed_by=self.server)

        report = FediReport.objects.get()
        self.assertEqual(report.account, CAROL)
        self.assertEqual(report.posts, [answer.ap_id])

    def test_a_flag_about_a_peer_s_answer_to_somebody_elsewhere_is_not_kept(self):
        dan = "https://peer.example/notes/dan"
        above = FediReply.objects.create(
            parent_note_id=dan,
            ap_id=f"{dan}/answer",
            author_actor_id="https://peer.example/users/dan",
            published=timezone.now(),
            audience="public",
        )
        answer = self.answer_from_carol(under=dan, above=above)
        flag = self.flag(CAROL, answer.ap_id)

        self.assertEqual(recipients(flag), set())
        deliver(flag, to="alice", signed_by=self.server)

        self.assertFalse(FediReport.objects.exists())

    def test_a_flag_about_a_peer_s_answer_to_one_of_our_answers_is_kept(self):
        note_id = "https://peer.example/notes/somewhere"
        ours = FediReply.objects.create(
            parent_note_id=note_id,
            ap_id=f"{self.alice.fediactor.actor_id}/notes/an-answer",
            author_actor_id=self.alice.fediactor.actor_id,
            published=timezone.now(),
            audience="public",
        )
        answer = self.answer_from_carol(under=note_id, above=ours)
        flag = self.flag(CAROL, answer.ap_id)

        self.assertEqual(recipients(flag), {"alice"})
        deliver(flag, to="alice", signed_by=self.server)

        self.assertEqual(FediReport.objects.get().posts, [answer.ap_id])

    def test_a_flag_about_an_answer_to_a_peer_under_one_of_our_posts_is_not_kept(self):
        note_id = a_post(self.alice)
        dans = FediReply.objects.create(
            parent=FediActivity.objects.get(object_id=note_id, type="Create"),
            parent_note_id=note_id,
            ap_id="https://peer.example/notes/dan-answers",
            author_actor_id="https://peer.example/users/dan",
            published=timezone.now(),
            audience="public",
        )
        answer = self.answer_from_carol(under=note_id, above=dans)
        flag = self.flag(CAROL, answer.ap_id)

        self.assertEqual(recipients(flag), set())
        deliver(flag, to="alice", signed_by=self.server)

        self.assertFalse(FediReport.objects.exists())

    def test_a_flag_about_nobody_here_is_not_kept(self):
        deliver(self.flag(CAROL), to="alice", signed_by=self.server)

        self.assertFalse(FediReport.objects.exists())

    def test_the_shared_inbox_hands_a_flag_to_the_account_it_reports(self):
        note_id = a_post(self.alice)
        request = RequestFactory().post(
            "/inbox",
            json.dumps(self.flag(note_id)),
            content_type=AP_CT,
            HTTP_SIGNATURE=A_SIGNATURE,
        )
        with patch("fedi.views._record_delivery", return_value=True) as recorded:
            shared_inbox(request)

        recorded.assert_called_once()
        self.assertEqual(recorded.call_args.args[1], self.alice)

    def test_a_flag_keeps_a_copy_of_the_posts_it_names_and_says_it_came_from_a_server(self):
        note_id = a_post(self.alice)

        deliver(self.flag(note_id), to="alice", signed_by=self.server)

        report = FediReport.objects.get()
        self.assertEqual(report.origin, ReportOrigin.SERVER)
        self.assertEqual(report.category, ReportCategory.OTHER)
        self.assertEqual(report.sent_by_server, "peer.example")
        self.assertEqual(report.snapshots.get().note_id, note_id)
        self.assertEqual(report.account_copy["handle"], "@alice")

    def test_a_flag_whose_id_is_too_long_to_keep_is_refused_once(self):
        flag = self.flag(self.alice.fediactor.actor_id, flag_id="https://peer.example/" + "x" * 600)

        self.assertIsNone(take_report(flag, PEER_SERVER))
        self.assertFalse(FediReport.objects.exists())


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class ReportAdminTests(TestCase):
    def test_the_admin_shows_reports_and_changes_none(self):
        alice = a_member("alice")
        report = file_report(reporter=alice, account=CAROL)
        staffer = a_member("staffer")
        staffer.is_staff = True
        staffer.save()
        for codename in ("view_fedireport", "change_fedireport", "delete_fedireport"):
            staffer.user_permissions.add(Permission.objects.get(codename=codename))
        self.client.force_login(staffer)

        listed = self.client.get(reverse("admin:fedi_fedireport_changelist"))
        deleting = self.client.post(
            reverse("admin:fedi_fedireport_delete", args=[report.pk]), {"post": "yes"}
        )
        self.client.post(
            reverse("admin:fedi_fedireport_change", args=[report.pk]), {"comment": "edited"}
        )

        self.assertEqual(listed.status_code, 200)
        self.assertEqual(deleting.status_code, 403)
        report.refresh_from_db()
        self.assertEqual(report.comment, "")
        self.assertIsNone(report.resolved_at)
