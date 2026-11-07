"""Reporting an account or a post: our moderators' queue, and the Flag both ways."""

import json
import uuid
from unittest.mock import patch

import bleach
from django.contrib.auth.models import Permission
from django.core.cache import cache
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from fedi.admin import mark_resolved
from fedi.models import (
    FediActivity,
    FediInboxActivity,
    FediInstanceActor,
    FediReaction,
    FediRemoteActivity,
    FediRemoteActor,
    FediReply,
    FediReport,
)
from fedi.services.addressing import recipients
from fedi.services.blocks import block
from fedi.services.reactions import put_reaction
from fedi.services.reports import FLAG_ADDRESS_MAX, file_report, resolve, take_report
from fedi.tasks import send_to_actor
from fedi.tests.fakes import A_SIGNATURE
from fedi.tests.test_peer_markup_bound import MOST_PARSED
from fedi.views import shared_inbox
from fedi.views_reports import REPORTS_PER_HOUR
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
    def setUp(self):
        self.alice = a_member("alice")
        FediRemoteActor.objects.create(id=CAROL, username="carol", host="peer.example")

    def test_a_report_passed_on_is_signed_by_the_server_and_names_nobody_here(self):
        note_id = a_peer_post()

        with (
            patch("fedi.tasks.send_to_actor.delay") as sent,
            self.captureOnCommitCallbacks(execute=True),
        ):
            report = file_report(
                reporter=self.alice, account=CAROL, posts=[note_id], comment="Spam.", forward=True
            )

        sender, target, payload = sent.call_args.args
        self.assertIsNone(sender)
        self.assertEqual(target, CAROL)
        self.assertEqual(payload["type"], "Flag")
        self.assertEqual(payload["actor"], FediInstanceActor.current().actor_id)
        self.assertEqual(payload["object"], [CAROL, note_id])
        self.assertEqual(payload["content"], "Spam.")
        self.assertEqual(payload["id"], report.ap_id)
        self.assertNotIn("alice", json.dumps(payload))
        self.assertTrue(report.forwarded)

    def test_a_report_kept_here_sends_nothing(self):
        with (
            patch("fedi.tasks.send_to_actor.delay") as sent,
            self.captureOnCommitCallbacks(execute=True),
        ):
            report = file_report(reporter=self.alice, account=CAROL)

        sent.assert_not_called()
        self.assertFalse(report.forwarded)

    def test_an_account_of_this_server_has_nowhere_else_to_be_reported(self):
        bob = a_member("bob")

        with (
            patch("fedi.tasks.send_to_actor.delay") as sent,
            self.captureOnCommitCallbacks(execute=True),
        ):
            report = file_report(reporter=self.alice, account=bob.fediactor.actor_id, forward=True)

        sent.assert_not_called()
        self.assertFalse(report.forwarded)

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

    def test_resolving_records_who_and_counts_only_what_was_open(self):
        file_report(reporter=self.alice, account=CAROL)
        file_report(reporter=self.alice, account=CAROL)

        self.assertEqual(resolve(FediReport.objects.all(), by=self.alice), 2)
        self.assertEqual(resolve(FediReport.objects.all(), by=self.alice), 0)
        self.assertEqual(FediReport.objects.filter(resolved_by=self.alice).count(), 2)


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class AFlagFromAnotherServerTests(TestCase):
    def setUp(self):
        self.alice = a_member("alice")
        self.server = {**a_peer(PEER_SERVER), "type": "Application"}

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

    def test_a_flag_whose_address_a_database_cannot_hold_is_refused_once(self):
        long_address = "https://peer.example/" + "x" * FLAG_ADDRESS_MAX
        ours = self.alice.fediactor.actor_id

        self.assertIsNone(take_report(self.flag(ours, flag_id=long_address), PEER_SERVER))
        self.assertIsNone(take_report(self.flag(ours), long_address))
        self.assertFalse(FediReport.objects.exists())

    def test_the_words_of_a_flag_are_parsed_only_so_far(self):
        flag = self.flag(self.alice.fediactor.actor_id)
        flag["content"] = ("<a " + " ".join(f"a{n}=1" for n in range(40_000)))[:231_892] + ">"

        with patch("fedi.utils.bleach.clean", wraps=bleach.clean) as cleaned:
            take_report(flag, PEER_SERVER)

        self.assertTrue(FediReport.objects.filter(ap_id=flag["id"]).exists())
        self.assertLessEqual(max(len(call.args[0]) for call in cleaned.call_args_list), MOST_PARSED)

    def test_a_flag_naming_only_a_post_reports_its_author(self):
        note_id = a_post(self.alice)

        deliver(self.flag(note_id), to="alice", signed_by=self.server)

        self.assertEqual(FediReport.objects.get().account, self.alice.fediactor.actor_id)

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
        self.assertEqual(recorded.call_args.args[1], "alice")


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class ReportPageTests(TestCase):
    def setUp(self):
        cache.clear()
        self.alice = a_member("alice")
        self.actor = self.alice.fediactor
        FediRemoteActor.objects.create(id=CAROL, username="carol", host="peer.example")
        self.note_id = a_peer_post()
        self.client.force_login(self.alice)

    def test_reporting_a_post_asks_what_is_wrong_and_offers_to_tell_its_server(self):
        page = self.client.get(reverse("report_account"), {"post": self.note_id})

        self.assertContains(page, "@carol@peer.example")
        self.assertContains(page, 'name="forward"')
        self.assertFalse(FediReport.objects.exists())

    def test_sending_it_files_the_report_against_the_post_s_author(self):
        with patch("fedi.tasks.send_to_actor.delay"):
            response = self.client.post(
                reverse("report_account"),
                {
                    "post": self.note_id,
                    "account": "https://example.com/users/alice",
                    "comment": "Spoils the ending.",
                    "next": "/network",
                },
            )

        self.assertRedirects(response, "/network", fetch_redirect_response=False)
        report = FediReport.objects.get()
        self.assertEqual(report.account, CAROL)
        self.assertEqual(report.posts, [self.note_id])
        self.assertEqual(report.reporter, self.alice)
        self.assertFalse(report.forwarded)

    def test_a_post_by_somebody_one_blocked_can_still_be_reported(self):
        with patch("fedi.tasks.send_to_actor.delay"):
            block(self.actor, CAROL)

        self.assertEqual(
            self.client.get(reverse("report_account"), {"post": self.note_id}).status_code, 200
        )

    def test_nobody_reports_themselves_or_a_post_this_server_never_held(self):
        own = a_post(self.alice)

        self.assertEqual(self.client.get(reverse("report_account"), {"post": own}).status_code, 404)
        self.assertEqual(
            self.client.get(
                reverse("report_account"), {"post": "https://peer.example/notes/unknown"}
            ).status_code,
            404,
        )

    def test_a_post_passed_on_is_named_the_way_its_server_minted_it(self):
        minted = "https://peer.example/notes/neodb-style/"
        a_peer_post(note_id=minted)

        with (
            patch("fedi.tasks.send_to_actor.delay") as sent,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.client.post(
                reverse("report_account"), {"post": minted.rstrip("/"), "forward": "on"}
            )

        self.assertEqual(sent.call_args.args[2]["object"], [CAROL, minted])

    def test_a_flood_of_reports_is_turned_away(self):
        for _ in range(REPORTS_PER_HOUR):
            self.client.post(reverse("report_account"), {"account": CAROL})

        response = self.client.post(reverse("report_account"), {"account": CAROL})

        self.assertEqual(response.status_code, 429)
        self.assertEqual(FediReport.objects.count(), REPORTS_PER_HOUR)

    def test_the_turn_of_the_hour_hands_no_fresh_allowance(self):
        with patch("moviebuff.throttle.time.time", return_value=7190.0):
            for _ in range(REPORTS_PER_HOUR):
                self.client.post(reverse("report_account"), {"account": CAROL})
        with patch("moviebuff.throttle.time.time", return_value=7210.0):
            response = self.client.post(reverse("report_account"), {"account": CAROL})

        self.assertEqual(response.status_code, 429)

    def test_a_peer_s_post_offers_to_report_it(self):
        held = FediRemoteActivity.objects.get(object_id=self.note_id)
        page = self.client.get(reverse("remote_note", args=[held.pk])).content.decode()

        self.assertIn(reverse("report_account"), page)

    def test_the_moderators_mark_reports_resolved_from_the_admin(self):
        file_report(reporter=self.alice, account=CAROL)
        request = RequestFactory().post("/admin/")
        request.user = self.alice

        modeladmin = type("Admin", (), {"message_user": lambda *args, **kwargs: None})()
        mark_resolved(modeladmin, request, FediReport.objects.all())

        self.assertIsNotNone(FediReport.objects.get().resolved_at)

    def test_a_moderator_who_may_only_read_reports_cannot_resolve_them(self):
        report = file_report(reporter=self.alice, account=CAROL)
        reader = a_member("reader")
        reader.is_staff = True
        reader.save()
        reader.user_permissions.add(Permission.objects.get(codename="view_fedireport"))
        self.client.force_login(reader)

        self.client.post(
            reverse("admin:fedi_fedireport_changelist"),
            {"action": "mark_resolved", "_selected_action": [report.pk]},
        )

        report.refresh_from_db()
        self.assertIsNone(report.resolved_at)

        reader.user_permissions.add(Permission.objects.get(codename="change_fedireport"))
        self.client.post(
            reverse("admin:fedi_fedireport_changelist"),
            {"action": "mark_resolved", "_selected_action": [report.pk]},
        )

        report.refresh_from_db()
        self.assertIsNotNone(report.resolved_at)
