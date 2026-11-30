"""The held mentions: the queue, what is decided about each note, and what is logged."""

import json
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from fedi.models import FediAccountBlock, FediActor, FediInboxActivity, FediRemoteActor
from fedi.services.spam import held_address
from moderation.models import Capability, ModerationAction
from moderation.selectors import waiting_for

from .harness import a_member, a_role, staff

Kind = ModerationAction.Kind
SENDER = "https://peer.example/users/spammer"
NOTE = "https://peer.example/notes/1"


def a_recipient(name: str) -> FediActor:
    member = get_user_model().objects.filter(username=name).first() or a_member(name)
    actor, _made = FediActor.objects.get_or_create(
        user=member,
        defaults={
            "actor_id": f"https://example.com/users/{name}",
            "inbox_url": f"https://example.com/users/{name}/inbox",
            "outbox_url": f"https://example.com/users/{name}/outbox",
            "followers_url": f"https://example.com/users/{name}/followers",
            "following_url": f"https://example.com/users/{name}/following",
        },
    )
    return actor


def a_held(
    recipient: FediActor,
    *,
    note: str = NOTE,
    sender: str = SENDER,
    content: str = "<p>Buy now</p>",
    reasons: tuple[str, ...] = ("mentions",),
    name: str = "Spam Bot",
    status: str = FediInboxActivity.HELD,
    kind: str = "Create",
    body: str = "",
) -> FediInboxActivity:
    written = {
        "type": kind,
        "actor": sender,
        "object": {"id": note, "type": "Note", "content": content},
    }
    return FediInboxActivity.objects.create(
        actor=recipient,
        body=body or json.dumps(written),
        status=status,
        held_reasons=list(reasons),
        held_actor={"id": sender, "preferredUsername": "spammer", "name": name},
        held_note_id=held_address(note),
        held_sender=held_address(sender),
    )


def messages_of(response) -> list[str]:
    return [str(message) for message in get_messages(response.wsgi_request)]


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class HeldTestCase(TestCase):
    def setUp(self):
        cache.clear()
        self.ana = a_recipient("ana")
        self.bea = a_recipient("bea")
        self.mod = staff("mod", a_role("Reports", 10, Capability.MANAGE_REPORTS))
        self.client.force_login(self.mod)

    def decide(self, *notes, action):
        return self.client.post(
            reverse("moderation_held_decide"), {"notes": list(notes), "action": action}
        )

    def log(self, kind):
        return ModerationAction.objects.filter(kind=kind)


class HeldAccessTests(HeldTestCase):
    def test_somebody_outside_the_staff_is_told_nothing_is_here(self):
        self.client.force_login(a_member("stranger"))

        self.assertEqual(self.client.get(reverse("moderation_held")).status_code, 404)
        self.assertEqual(self.decide(NOTE, action="release").status_code, 404)

    def test_a_moderator_without_the_capability_is_refused(self):
        self.client.force_login(staff("lurker", a_role("Log", 5, Capability.VIEW_AUDIT_LOG)))

        self.assertEqual(self.client.get(reverse("moderation_held")).status_code, 403)
        self.assertEqual(self.decide(NOTE, action="release").status_code, 403)

    def test_a_decision_is_not_taken_by_a_plain_visit(self):
        self.assertEqual(self.client.get(reverse("moderation_held_decide")).status_code, 405)

    def test_the_tab_is_offered_to_whoever_handles_reports(self):
        page = self.client.get(reverse("moderation_held"))

        self.assertContains(page, f'href="{reverse("moderation_held")}"')


class HeldQueueTests(HeldTestCase):
    def test_a_note_sent_to_several_members_is_one_line_oldest_first(self):
        newer = a_held(self.ana, note="https://peer.example/notes/2", content="<p>second</p>")
        first = a_held(self.ana, content="<p>first</p>", reasons=("keyword",))
        a_held(self.bea, content="<p>first</p>", reasons=("keyword", "mentions"))
        FediInboxActivity.objects.filter(pk=newer.pk).update(
            created_at=timezone.now() + timedelta(minutes=5)
        )

        page = self.client.get(reverse("moderation_held"))

        groups = page.context["groups"]
        self.assertEqual([group["key"] for group in groups], [str(first.pk), str(newer.pk)])
        self.assertEqual(groups[0]["addressed"], 2)
        self.assertEqual(len(groups[0]["rows"]), 2)
        self.assertEqual(groups[0]["codes"], ["keyword", "mentions"])
        self.assertEqual(page.context["total"], 2)
        self.assertContains(page, "contains a listed word")
        self.assertContains(page, "mentions many members here")
        self.assertContains(page, "addressed to 2 members")

    def test_the_sender_and_the_text_are_read_off_the_row(self):
        a_held(
            self.ana,
            content='<p>Hello</p><p>there <a href="https://spam.example/x">buy</a> '
            '<a class="mention" href="https://example.com/@ana">@ana</a> '
            "it&#x27;s &amp;lt;b&amp;gt;</p>",
        )

        group = self.client.get(reverse("moderation_held")).context["groups"][0]

        self.assertEqual(group["text"], "Hello there buy @ana it's &lt;b&gt;")
        self.assertEqual(group["links"], ["https://spam.example/x"])
        self.assertEqual(group["sender"]["handle"], "@spammer@peer.example")
        self.assertEqual(group["sender"]["address"], SENDER)
        self.assertEqual(group["sender"]["server"], "peer.example")

    def test_hostile_markup_is_drawn_as_plain_text(self):
        a_held(
            self.ana,
            name='<img src=x onerror="alert(3)">',
            content='<p>Hi <script>alert(1)</script><img src=x onerror="alert(2)"> '
            '<a href="javascript:alert(4)">click</a></p>',
        )

        page = self.client.get(reverse("moderation_held"))

        body = page.content.decode()
        self.assertNotIn("<script>alert", body)
        self.assertNotIn("<img src=x", body)
        self.assertNotIn('href="javascript:', body)
        self.assertEqual(page.context["groups"][0]["links"], [])

    def test_a_long_text_is_cut(self):
        a_held(self.ana, content="<p>" + "word " * 500 + "</p>")

        group = self.client.get(reverse("moderation_held")).context["groups"][0]

        self.assertLessEqual(len(group["text"]), 400)

    def test_a_body_that_names_no_note_is_still_a_line_of_its_own(self):
        FediInboxActivity.objects.create(actor=self.ana, body="[1]", status=FediInboxActivity.HELD)
        FediInboxActivity.objects.create(actor=self.ana, body="{}", status=FediInboxActivity.HELD)

        page = self.client.get(reverse("moderation_held"))

        self.assertEqual(page.status_code, 200)
        self.assertEqual(len(page.context["groups"]), 2)

    def test_a_body_postgresql_cannot_read_as_json_breaks_nothing(self):
        for n, hostile in enumerate(('"a\\u0000b"', "NaN", '"\\ud800"')):
            written = (
                f'{{"type": "Create", "actor": "{SENDER}", "object": '
                f'{{"id": "{NOTE}/{n}", "type": "Note", "content": {hostile}}}}}'
            )
            json.loads(written)
            a_held(self.ana, note=f"{NOTE}/{n}", body=written)
        self.client.force_login(
            staff("dash", a_role("Dash", 20, Capability.VIEW_DASHBOARD, Capability.MANAGE_REPORTS))
        )

        page = self.client.get(reverse("moderation_held"))
        home = self.client.get(reverse("moderation_home"))
        with patch("moderation.services.spam.reject_held", return_value=True) as reject:
            self.decide(*[group["key"] for group in page.context["groups"]], action="reject")

        self.assertEqual(page.status_code, 200)
        self.assertEqual(len(page.context["groups"]), 3)
        self.assertEqual(home.status_code, 200)
        self.assertEqual(reject.call_count, 3)

    def test_a_note_id_another_sender_copied_is_a_line_of_its_own(self):
        copier = "https://copier.example/users/c"
        a_held(self.ana, content="<p>the real one</p>")
        a_held(self.bea, sender=copier, content="<p>the copy</p>")

        groups = self.client.get(reverse("moderation_held")).context["groups"]

        self.assertEqual(
            [(group["sender"]["address"], group["text"]) for group in groups],
            [(SENDER, "the real one"), (copier, "the copy")],
        )

    def test_the_newest_version_is_shown_and_releasing_all_of_them_is_said(self):
        a_held(self.ana, content="<p>harmless</p>")
        a_held(self.bea, content="<p>harmless</p>")
        edit = a_held(self.ana, kind="Update", content="<p>now with spam</p>")
        FediInboxActivity.objects.filter(pk=edit.pk).update(
            created_at=timezone.now() + timedelta(minutes=5)
        )

        page = self.client.get(reverse("moderation_held"))

        group = page.context["groups"][0]
        self.assertEqual(len(page.context["groups"]), 1)
        self.assertEqual(group["text"], "now with spam")
        self.assertEqual(group["versions"], 2)
        self.assertEqual(group["addressed"], 2)
        self.assertContains(page, "2 versions: the newest is shown")
        self.assertContains(page, "with every version of it")

    def test_a_link_dressed_as_a_mention_is_shown_as_a_link(self):
        a_held(
            self.ana,
            content='<p><a class="mention" href="https://pills.example/buy">Click</a> '
            '<a class="mention hashtag" href="https://peer.example/tags/x">#x</a></p>',
        )

        group = self.client.get(reverse("moderation_held")).context["groups"][0]

        self.assertEqual(
            group["links"], ["https://pills.example/buy", "https://peer.example/tags/x"]
        )

    def test_what_is_not_held_is_not_listed(self):
        a_held(self.ana, status=FediInboxActivity.REJECTED)
        a_held(self.ana, note="https://peer.example/notes/9", status=FediInboxActivity.PROCESSED)

        page = self.client.get(reverse("moderation_held"))

        self.assertEqual(page.context["groups"], [])
        self.assertContains(page, "No mention is held.")

    def test_the_sender_s_page_is_linked_when_it_opens(self):
        a_held(self.ana)
        self.mod = staff(
            "fed", a_role("Fed", 20, Capability.MANAGE_REPORTS, Capability.MANAGE_FEDERATION)
        )
        self.client.force_login(self.mod)
        before = self.client.get(reverse("moderation_held"))
        FediRemoteActor.objects.create(id=SENDER, username="spammer", host="peer.example")

        after = self.client.get(reverse("moderation_held"))

        self.assertNotContains(before, reverse("moderation_remote_account"))
        self.assertContains(after, reverse("moderation_remote_account"))

    def test_the_queue_goes_on_a_screenful_at_a_time(self):
        for n in range(35):
            a_held(self.ana, note=f"https://peer.example/notes/p{n}")

        first = self.client.get(reverse("moderation_held"))
        rest = self.client.get(first.context["next_page_url"], HTTP_HX_REQUEST="true")

        self.assertEqual(len(first.context["groups"]), 30)
        self.assertEqual(len(rest.context["groups"]), 5)
        self.assertNotContains(rest, "<h1")


class HeldDecisionTests(HeldTestCase):
    def setUp(self):
        super().setUp()
        self.first = a_held(self.ana, reasons=("mentions",))
        self.second = a_held(self.bea, reasons=("keyword",))
        self.key = str(self.first.pk)

    def test_releasing_a_note_lets_every_delivery_of_it_through_and_says_so(self):
        with patch("moderation.services.spam.release_held", return_value=True) as release:
            response = self.decide(self.key, action="release")

        self.assertRedirects(response, reverse("moderation_held"), fetch_redirect_response=False)
        self.assertEqual(
            {call.args[0].pk for call in release.call_args_list}, {self.first.pk, self.second.pk}
        )
        line = self.log(Kind.MENTION_RELEASED).get()
        self.assertEqual(line.by, self.mod)
        self.assertEqual(line.target_label, "@spammer@peer.example")
        self.assertEqual(line.target_ref, f"account:{SENDER}")
        self.assertEqual(line.data, {"rows": 2, "reasons": ["keyword", "mentions"]})
        self.assertEqual(messages_of(response), ["1 note released."])

    def test_rejecting_drops_them_and_logs_it(self):
        with patch("moderation.services.spam.reject_held", return_value=True) as reject:
            response = self.decide(self.key, action="reject")

        self.assertEqual(reject.call_count, 2)
        self.assertEqual(self.log(Kind.MENTION_REJECTED).get().data["rows"], 2)
        self.assertFalse(FediAccountBlock.objects.exists())
        self.assertEqual(messages_of(response), ["1 note rejected."])

    def test_several_notes_are_decided_at_once_each_logged(self):
        other = "https://peer.example/notes/2"
        elsewhere = a_held(self.ana, note=other, sender="https://other.example/users/x")

        with patch("moderation.services.spam.reject_held", return_value=True):
            response = self.decide(str(self.second.pk), str(elsewhere.pk), action="reject")

        self.assertEqual(self.log(Kind.MENTION_REJECTED).count(), 2)
        self.assertEqual(messages_of(response), ["2 notes rejected."])

    def test_a_note_decided_by_somebody_else_meanwhile_is_left_alone(self):
        with patch("moderation.services.spam.release_held", return_value=False):
            response = self.decide(self.key, action="release")

        self.assertFalse(self.log(Kind.MENTION_RELEASED).exists())
        self.assertEqual(messages_of(response), ["Those notes were decided already."])

    def test_a_note_that_is_not_held_is_not_decided(self):
        with patch("moderation.services.spam.release_held") as release:
            self.decide(
                "https://peer.example/notes/unknown", "99999999", "1" * 40, action="release"
            )

        release.assert_not_called()
        self.assertFalse(ModerationAction.objects.exists())

    def test_suspending_rejects_every_held_note_of_the_sender_and_suspends_it(self):
        other = "https://peer.example/notes/2"
        a_held(self.ana, note=other)
        stranger = a_held(self.ana, note="https://x.example/n", sender="https://x.example/users/x")
        self.mod = staff(
            "fed", a_role("Fed", 20, Capability.MANAGE_REPORTS, Capability.MANAGE_FEDERATION)
        )
        self.client.force_login(self.mod)

        with patch("moderation.services.spam.reject_held", return_value=True) as reject:
            with self.captureOnCommitCallbacks(execute=True):
                response = self.decide(self.key, action="suspend")

        rejected = {call.args[0].pk for call in reject.call_args_list}
        self.assertNotIn(stranger.pk, rejected)
        self.assertEqual(len(rejected), 3)
        self.assertEqual(self.log(Kind.MENTION_REJECTED).count(), 2)
        block = FediAccountBlock.objects.get()
        self.assertEqual(block.actor_id, SENDER)
        self.assertEqual(block.severity, FediAccountBlock.Severity.SUSPEND)
        self.assertEqual(self.log(Kind.ACCOUNT_SUSPENDED).get().target_ref, f"account:{SENDER}")
        self.assertEqual(messages_of(response), ["2 notes rejected.", "1 account suspended."])

    def test_suspending_needs_the_right_to_handle_other_servers(self):
        with patch("moderation.services.spam.reject_held", return_value=True) as reject:
            response = self.decide(self.key, action="suspend")

        self.assertEqual(response.status_code, 403)
        reject.assert_not_called()
        self.assertFalse(FediAccountBlock.objects.exists())

    def test_the_button_to_suspend_is_only_drawn_for_whoever_may(self):
        page = self.client.get(reverse("moderation_held"))
        self.assertNotContains(page, 'value="suspend"')

        self.client.force_login(
            staff("fed", a_role("Fed", 20, Capability.MANAGE_REPORTS, Capability.MANAGE_FEDERATION))
        )
        self.assertContains(self.client.get(reverse("moderation_held")), 'value="suspend"')

    def test_nothing_ticked_or_an_unknown_action_is_an_error_not_a_decision(self):
        none = self.client.post(reverse("moderation_held_decide"), {"action": "release"})
        odd = self.decide(self.key, action="delete-everything")

        self.assertEqual(messages_of(none), ["Tick at least one note."])
        self.assertEqual(odd.status_code, 302)
        self.assertFalse(ModerationAction.objects.exists())


class HeldWaitingTests(HeldTestCase):
    def test_a_note_delivered_to_several_members_waits_once_on_the_home_page(self):
        a_held(self.ana)
        a_held(self.bea)
        a_held(self.ana, note="https://peer.example/notes/2")
        a_held(self.ana, note="https://peer.example/notes/3", status=FediInboxActivity.REJECTED)
        self.client.force_login(
            staff("dash", a_role("Dash", 20, Capability.VIEW_DASHBOARD, Capability.MANAGE_REPORTS))
        )

        counted = {queue["key"]: queue["count"] for queue in waiting_for(self.mod)}
        page = self.client.get(reverse("moderation_home"))

        self.assertEqual(counted["held"], 2)
        self.assertContains(page, "held mentions")
        self.assertContains(page, reverse("moderation_held"))

    def test_a_queue_the_role_does_not_handle_is_not_counted(self):
        a_held(self.ana)
        reader = staff("reader", a_role("Appeals", 5, Capability.MANAGE_APPEALS))

        self.assertNotIn("held", [queue["key"] for queue in waiting_for(reader)])


class HeldLogTests(HeldTestCase):
    def test_a_decision_reads_in_the_log_with_its_reasons(self):
        first = a_held(self.ana, reasons=("new_account",))
        a_held(self.bea, reasons=("new_account",))
        with patch("moderation.services.spam.release_held", return_value=True):
            self.decide(str(first.pk), action="release")
        self.client.force_login(staff("reader", a_role("Readers", 60, Capability.VIEW_AUDIT_LOG)))

        page = self.client.get(reverse("moderation_log"), {"group": "held"})

        self.assertContains(page, "released a held mention from")
        self.assertContains(page, "@spammer@peer.example")
        self.assertContains(page, "an account new here, with a link")
        self.assertContains(page, "2 deliveries")
