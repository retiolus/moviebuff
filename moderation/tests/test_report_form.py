"""A member reporting an account or one of its posts: what is asked, and what is kept."""

import uuid
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse

from fedi.models import FediRemoteActivity, FediRemoteActor, FediReport, ReportCategory
from fedi.services.blocks import block, mute
from fedi.tests.test_peer_dates import UNKEEPABLE
from moderation.models import ServerRule
from moderation.views.report_form import REPORTS_PER_HOUR
from notifications.tests.harness import a_member, a_post

CAROL = "https://peer.example/users/carol"


def a_peer_post(author=CAROL, *, note_id=None, words="…", **fields):
    note_id = note_id or f"https://peer.example/notes/{uuid.uuid4()}"
    activity_id = f"https://peer.example/act/{uuid.uuid4()}"
    FediRemoteActivity.objects.create(
        remote_actor_id=author,
        ap_id=activity_id,
        type="Create",
        object_id=note_id.rstrip("/"),
        payload={
            "id": activity_id,
            "type": "Create",
            "actor": author,
            "object": {
                "id": note_id,
                "type": "Note",
                "attributedTo": author,
                "content": f"<p>{words}</p>",
                "to": ["https://www.w3.org/ns/activitystreams#Public"],
                **fields,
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
class ReportPageTests(TestCase):
    def setUp(self):
        cache.clear()
        self.alice = a_member("alice")
        self.actor = self.alice.fediactor
        FediRemoteActor.objects.create(id=CAROL, username="carol", host="peer.example")
        self.note_id = a_peer_post(words="Spoils everything")
        self.client.force_login(self.alice)

    def send(self, **fields):
        data = {"category": ReportCategory.OTHER, "next": "/network", **fields}
        with patch("fedi.tasks.send_to_actor.apply_async"):
            return self.client.post(reverse("report_account"), data)

    def test_reporting_a_post_asks_what_is_wrong_and_offers_to_tell_its_server(self):
        page = self.client.get(reverse("report_account"), {"post": self.note_id})

        self.assertContains(page, "@carol@peer.example")
        self.assertContains(page, 'name="forward"')
        self.assertContains(page, "Spoils everything")
        self.assertContains(page, f'value="{self.note_id}" id="post-1" checked')
        self.assertFalse(FediReport.objects.exists())

    def test_the_account_s_latest_posts_are_offered_to_tick(self):
        later = a_peer_post(words="Another one")

        page = self.client.get(reverse("report_account"), {"account": CAROL})

        self.assertContains(page, "Another one")
        self.assertContains(page, "Spoils everything")
        self.assertEqual(
            {post["note_id"] for post in page.context["offered"]}, {later, self.note_id}
        )

    def test_a_post_dated_where_no_database_could_keep_it_is_offered_and_kept_undated(self):
        for moment in UNKEEPABLE:
            with self.subTest(moment):
                note_id = a_peer_post(words="Dated nowhere", published=moment)

                for asked in ({"account": CAROL}, {"post": note_id}):
                    self.assertContains(
                        self.client.get(reverse("report_account"), asked), "Dated nowhere"
                    )
                self.send(account=CAROL, posts=[note_id])

                copy = FediReport.objects.latest("pk").snapshots.get()
                self.assertEqual(copy.note_id, note_id)
                self.assertIsNone(copy.published)

    def test_sending_it_files_the_report_against_the_post_s_author(self):
        response = self.send(
            post=self.note_id,
            account="https://example.com/users/alice",
            posts=[self.note_id],
            comment="Spoils the ending.",
            category=ReportCategory.SPAM,
        )

        self.assertRedirects(response, "/network", fetch_redirect_response=False)
        report = FediReport.objects.get()
        self.assertEqual(report.account, CAROL)
        self.assertEqual(report.posts, [self.note_id])
        self.assertEqual(report.reporter, self.alice)
        self.assertEqual(report.category, ReportCategory.SPAM)
        self.assertEqual(report.forward, "")
        self.assertEqual(report.snapshots.get().note_id, self.note_id)

    def test_a_post_the_form_never_offered_is_not_kept(self):
        response = self.send(account=CAROL, posts=["https://elsewhere.example/notes/1"])

        self.assertEqual(response.status_code, 400)
        self.assertFalse(FediReport.objects.exists())

    def test_a_broken_rule_must_be_named_and_is_kept_as_it_read(self):
        rule = ServerRule.objects.create(position=1, text="Be kind")

        refused = self.send(account=CAROL, category=ReportCategory.VIOLATION)
        self.send(account=CAROL, category=ReportCategory.VIOLATION, rules=[rule.pk])

        self.assertEqual(refused.status_code, 400)
        self.assertEqual(FediReport.objects.get().rules, [{"id": rule.pk, "text": "Be kind"}])

    def test_muting_an_author_is_no_way_into_what_they_kept_to_followers(self):
        hidden = a_peer_post(words="Followers only words")
        row = FediRemoteActivity.objects.get(object_id=hidden)
        row.payload["to"] = row.payload["object"]["to"] = [f"{CAROL}/followers"]
        row.save()
        self.assertEqual(
            self.client.get(reverse("report_account"), {"post": hidden}).status_code, 404
        )

        mute(self.actor, CAROL)
        page = self.client.get(reverse("report_account"), {"post": hidden})

        self.assertEqual(page.status_code, 200)
        self.assertNotContains(page, "Followers only words")

    def test_an_address_that_could_name_nothing_is_not_looked_up(self):
        # PostgreSQL refuses a NUL in a query, so asking would be a 500 there.
        with patch("moderation.views.report_form.reportable_post") as looked_up:
            answer = self.client.get(
                reverse("report_account"), {"post": "https://peer.example/n/a\x00b"}
            )

        self.assertEqual(answer.status_code, 404)
        looked_up.assert_not_called()

    def test_without_a_published_rule_breaking_one_is_not_offered(self):
        page = self.client.get(reverse("report_account"), {"account": CAROL})

        self.assertNotContains(page, 'value="violation"')
        self.assertEqual(self.send(account=CAROL, category="violation").status_code, 400)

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
            patch("fedi.tasks.send_to_actor.apply_async") as sending,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.client.post(
                reverse("report_account"),
                {
                    "post": minted.rstrip("/"),
                    "posts": [minted],
                    "forward": "on",
                    "category": ReportCategory.OTHER,
                },
            )

        self.assertEqual(sending.call_args.kwargs["args"][2]["object"], [CAROL, minted])

    def test_a_flood_of_reports_is_turned_away(self):
        for _ in range(REPORTS_PER_HOUR):
            self.send(account=CAROL)

        response = self.send(account=CAROL)

        self.assertEqual(response.status_code, 429)
        self.assertEqual(FediReport.objects.count(), REPORTS_PER_HOUR)

    def test_the_turn_of_the_hour_hands_no_fresh_allowance(self):
        with patch("moviebuff.throttle.time.time", return_value=7190.0):
            for _ in range(REPORTS_PER_HOUR):
                self.send(account=CAROL)
        with patch("moviebuff.throttle.time.time", return_value=7210.0):
            response = self.send(account=CAROL)

        self.assertEqual(response.status_code, 429)

    def test_a_peer_s_post_offers_to_report_it(self):
        held = FediRemoteActivity.objects.get(object_id=self.note_id)
        page = self.client.get(reverse("remote_note", args=[held.pk])).content.decode()

        self.assertIn(reverse("report_account"), page)

    def test_signed_out_the_post_menu_leads_to_the_public_form(self):
        self.client.logout()
        held = FediRemoteActivity.objects.get(object_id=self.note_id)

        page = self.client.get(reverse("remote_note", args=[held.pk])).content.decode()

        self.assertIn(f"{reverse('about_report')}?url=", page)
        self.assertNotIn(reverse("report_account"), page)
