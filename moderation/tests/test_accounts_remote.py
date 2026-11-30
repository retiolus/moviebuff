"""Accounts of other servers, for whoever moderates them: the list, a page, what is done."""

from datetime import timedelta
from unittest.mock import patch
from urllib.parse import quote, urlencode

from django.core.cache import cache
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from fedi.models import (
    FediAccountBlock,
    FediFollowing,
    FediRemoteActor,
    FediRemovedPost,
    FediReply,
    FediReport,
    ReportOutcome,
)
from fedi.services.reports import file_report
from moderation.models import AccountNote, Capability, ModerationAction
from moderation.tasks import purge_remote_account
from notifications.tests.harness import a_member as a_federated_member

from .harness import a_member, a_role, staff
from .test_report_form import a_peer_post

CAROL = "https://bad.example/users/carol"
DAN = "https://fine.example/users/dan"
LIMIT = FediAccountBlock.Severity.LIMIT
SUSPEND = FediAccountBlock.Severity.SUSPEND


def linked(address: str = CAROL) -> str:
    """The address of an account's page as the templates' ``urlencode`` filter spells it."""
    return f"{reverse('moderation_remote_account')}?id={quote(address, safe='/')}"


def account_url(name: str = "moderation_remote_account", address: str = CAROL) -> str:
    return f"{reverse(name)}?{urlencode({'id': address})}"


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class AccountsTestCase(TestCase):
    def setUp(self):
        cache.clear()
        self.mod = staff(
            "mod",
            a_role(
                "Federation",
                10,
                Capability.MANAGE_FEDERATION,
                Capability.MANAGE_REPORTS,
                Capability.VIEW_AUDIT_LOG,
            ),
        )
        FediRemoteActor.objects.create(
            id=CAROL, username="carol", display_name="Carol C.", host="bad.example"
        )
        FediRemoteActor.objects.create(id=DAN, username="dan", host="fine.example")
        self.client.force_login(self.mod)

    def log(self, kind):
        return ModerationAction.objects.filter(kind=kind)

    def block(self, severity=SUSPEND, reason="", address=CAROL):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(
                account_url("moderation_remote_account_block", address),
                {"severity": severity, "reason": reason},
            )


class AccessTests(AccountsTestCase):
    def test_a_stranger_is_answered_404_and_staff_without_the_capability_403(self):
        pages = [
            ("get", reverse("moderation_accounts")),
            ("get", account_url()),
            ("get", account_url("moderation_remote_account_block")),
            ("get", account_url("moderation_remote_account_post_remove")),
            ("post", account_url("moderation_remote_account_post_remove")),
            ("post", account_url("moderation_remote_account_post")),
            ("post", account_url("moderation_remote_account_note")),
        ]
        reader = staff("reader", a_role("Readers", 5, Capability.VIEW_AUDIT_LOG))
        for who, status in ((a_member("nobody"), 404), (reader, 403)):
            self.client.force_login(who)
            for method, url in pages:
                with self.subTest(who=who.username, url=url):
                    self.assertEqual(getattr(self.client, method)(url).status_code, status)

    def test_the_address_asked_for_must_name_an_account_of_another_server_that_is_known(self):
        for address in (
            "",
            "http://bad.example/users/carol",
            "javascript:alert(1)",
            "https://bad.example/users/nobody",
            "https://example.com/users/mod",
            "https://bad.example/" + "a" * 500,
            "https://bad.example/\x00",
        ):
            with self.subTest(address=address[:40]):
                self.assertEqual(self.client.get(account_url(address=address)).status_code, 404)
        self.assertEqual(self.client.get(reverse("moderation_remote_account")).status_code, 404)

    def test_an_account_a_block_or_the_log_remembers_has_a_page_after_its_row_went(self):
        gone = "https://gone.example/users/zed"
        FediAccountBlock.objects.create(actor_id=gone, handle="@zed@gone.example", severity=SUSPEND)

        page = self.client.get(account_url(address=gone))

        self.assertContains(page, "@zed@gone.example")
        self.assertContains(page, "This server holds no account of it any more.")

    def test_writes_are_post_only(self):
        for name in ("moderation_remote_account_post", "moderation_remote_account_note"):
            self.assertEqual(self.client.get(account_url(name)).status_code, 405)


class ListTests(AccountsTestCase):
    def rows(self, **asked):
        page = self.client.get(reverse("moderation_accounts"), asked)
        return [row["handle"] for row in page.context["rows"]]

    def test_the_accounts_known_are_listed_with_how_they_are_kept(self):
        self.block(LIMIT)

        page = self.client.get(reverse("moderation_accounts"))

        kept = {row["handle"]: row["severity"] for row in page.context["rows"]}
        self.assertEqual(kept, {"@carol@bad.example": LIMIT, "@dan@fine.example": None})
        self.assertContains(page, "Limited")

    def test_the_list_narrows_to_limited_and_suspended_accounts_purged_ones_included(self):
        FediAccountBlock.objects.create(actor_id=CAROL, severity=LIMIT)
        FediAccountBlock.objects.create(
            actor_id="https://gone.example/users/zed",
            handle="@zed@gone.example",
            severity=SUSPEND,
            purged_at=timezone.now(),
        )

        self.assertEqual(self.rows(state="limited"), ["@carol@bad.example"])
        self.assertEqual(self.rows(state="suspended"), ["@zed@gone.example"])
        self.assertEqual(len(self.rows(state="nonsense")), 2)
        self.assertContains(
            self.client.get(reverse("moderation_accounts"), {"state": "suspended"}), "Purged"
        )

    def test_the_list_is_searched_by_handle_name_or_address_and_by_server(self):
        self.assertEqual(self.rows(q="@carol@bad"), ["@carol@bad.example"])
        self.assertEqual(self.rows(q="Carol C"), ["@carol@bad.example"])
        self.assertEqual(self.rows(q="fine.example/users"), ["@dan@fine.example"])
        self.assertEqual(self.rows(server="fine.example"), ["@dan@fine.example"])
        self.assertEqual(self.rows(q="nobody"), [])
        self.block(LIMIT)
        self.assertEqual(self.rows(state="limited", q="Carol"), ["@carol@bad.example"])
        self.assertEqual(self.rows(state="limited", server="fine.example"), [])

    def test_the_tab_is_offered_to_whoever_manages_federation(self):
        page = self.client.get(reverse("moderation_servers"))

        self.assertContains(page, reverse("moderation_accounts"))


class SortTests(AccountsTestCase):
    def setUp(self):
        super().setUp()
        FediRemoteActor.objects.create(
            id="https://alpha.example/users/zed", username="Zed", host="alpha.example"
        )
        now = timezone.now()
        for days, address in enumerate([DAN, CAROL, "https://alpha.example/users/zed"]):
            FediRemoteActor.objects.filter(id=address).update(created_at=now - timedelta(days=days))

    def rows(self, **asked):
        page = self.client.get(reverse("moderation_accounts"), asked)
        return [row["handle"] for row in page.context["rows"]]

    def test_accounts_come_newest_seen_first_and_sort_by_name_or_server(self):
        dan, carol, zed = "@dan@fine.example", "@carol@bad.example", "@Zed@alpha.example"

        self.assertEqual(self.rows(), [dan, carol, zed])
        self.assertEqual(self.rows(sort="name"), [carol, dan, zed])
        self.assertEqual(self.rows(sort="server"), [zed, carol, dan])
        self.assertEqual(self.rows(sort="nonsense"), [dan, carol, zed])

    def test_kept_away_accounts_sort_too_a_purged_one_last_by_first_seen(self):
        FediAccountBlock.objects.create(actor_id=CAROL, severity=SUSPEND)
        FediAccountBlock.objects.create(actor_id=DAN, severity=SUSPEND)
        FediAccountBlock.objects.create(
            actor_id="https://gone.example/users/amy",
            handle="@amy@gone.example",
            severity=SUSPEND,
            purged_at=timezone.now(),
        )
        dan, carol, amy = "@dan@fine.example", "@carol@bad.example", "@amy@gone.example"

        self.assertEqual(self.rows(state="suspended"), [dan, carol, amy])
        self.assertEqual(self.rows(state="suspended", sort="name"), [amy, carol, dan])
        self.assertEqual(self.rows(state="suspended", sort="server"), [carol, dan, amy])

    def test_the_list_narrows_to_accounts_a_member_here_follows(self):
        actor = a_federated_member("bea").fediactor
        FediFollowing.objects.create(
            actor=actor, remote_actor_id=f"{CAROL}/", state=FediFollowing.ACCEPTED
        )
        FediFollowing.objects.create(actor=actor, remote_actor_id=DAN)
        FediAccountBlock.objects.create(actor_id=CAROL, severity=LIMIT)

        self.assertEqual(self.rows(followed="1"), ["@carol@bad.example"])
        self.assertEqual(self.rows(state="limited", followed="1"), ["@carol@bad.example"])
        self.assertEqual(len(self.rows(followed="yes")), 3)

    def test_the_next_page_keeps_the_sort_and_the_filters(self):
        actor = a_federated_member("bea").fediactor
        for n in range(51):
            address = f"https://many.example/users/u{n:02d}"
            FediRemoteActor.objects.create(id=address, username=f"u{n:02d}", host="many.example")
            FediFollowing.objects.create(
                actor=actor, remote_actor_id=address, state=FediFollowing.ACCEPTED
            )
        asked = {"sort": "server", "followed": "1"}

        page = self.client.get(reverse("moderation_accounts"), asked)
        rest = self.client.get(page.context["next_page_url"])

        self.assertIn("sort=server", page.context["next_page_url"])
        self.assertIn("followed=1", page.context["next_page_url"])
        self.assertEqual([row["handle"] for row in rest.context["rows"]], ["@u50@many.example"])

    def test_reading_the_list_costs_the_same_however_long_it_is(self):
        url = reverse("moderation_accounts")
        views = ({"followed": "1", "sort": "name"}, {"state": "limited"}, {"sort": "server"})

        def costs():
            counted = []
            for asked in views:
                with CaptureQueriesContext(connection) as queries:
                    self.client.get(url, asked)
                counted.append(len(queries))
            return counted

        actor = a_federated_member("bea").fediactor

        def more(*numbers):
            for n in numbers:
                address = f"https://many.example/users/u{n}"
                FediRemoteActor.objects.create(id=address, username=f"u{n}", host="many.example")
                FediFollowing.objects.create(
                    actor=actor, remote_actor_id=address, state=FediFollowing.ACCEPTED
                )
                FediAccountBlock.objects.create(actor_id=address, severity=LIMIT)

        more(0)
        costs()
        few = costs()
        more(*range(1, 8))

        self.assertEqual(costs(), few)
        self.assertEqual(len(self.rows(state="limited")), 8)
        self.assertEqual(len(self.rows(followed="1")), 8)


class PageTests(AccountsTestCase):
    def test_the_page_says_who_how_it_is_kept_and_what_is_held_of_it(self):
        note_id = a_peer_post(CAROL, words="Spoils everything")
        FediReply.objects.create(
            parent_note_id="https://example.com/notes/1",
            ap_id="https://bad.example/notes/answer",
            author_actor_id=CAROL,
            content_html="<p>An answer</p>",
            published=timezone.now(),
        )
        file_report(reporter=a_member("alice"), account=CAROL, posts=[note_id])
        self.block(SUSPEND, reason="Harassing")

        page = self.client.get(account_url())

        self.assertContains(page, "Carol C.")
        self.assertContains(page, "Harassing")
        self.assertContains(page, "Spoils everything")
        self.assertContains(page, "An answer")
        self.assertEqual(page.context["figures"]["posts"], 1)
        self.assertEqual(page.context["figures"]["answers"], 1)
        self.assertEqual(page.context["figures"]["reports_about"], 1)
        self.assertEqual(len(page.context["open_reports"]), 1)
        self.assertContains(page, "Suspended")

    def test_a_quote_reads_as_its_author_wrote_it_entities_and_paragraphs_included(self):
        kept = a_peer_post(CAROL, words="The artist&#x27;s cut</p><p>is &lt;long&gt;")
        removed = a_peer_post(CAROL, words="The editor&#x27;s cut")
        FediRemovedPost.objects.create(note_id=removed, author_id=CAROL)
        FediReply.objects.create(
            parent_note_id="https://example.com/notes/1",
            ap_id="https://bad.example/notes/answer",
            author_actor_id=CAROL,
            content_html="<p>Fish &amp; chips &amp;lt;b&amp;gt;</p>",
            published=timezone.now(),
        )

        page = self.client.get(account_url())

        self.assertEqual(page.context["posts"][0]["note_id"], kept)
        self.assertEqual(page.context["posts"][0]["text"], "The artist's cut is <long>")
        self.assertEqual(page.context["answers"][0]["text"], "Fish & chips &lt;b&gt;")
        self.assertEqual(page.context["removed"][0]["text"], "The editor's cut")
        self.assertContains(page, "The artist&#x27;s cut is &lt;long&gt;")
        self.assertNotContains(page, "&amp;#x27;")

    def test_a_removed_post_is_listed_apart_with_a_button_to_restore_it(self):
        note_id = a_peer_post(CAROL, words="Spoils everything")
        FediRemovedPost.objects.create(note_id=note_id, author_id=CAROL)

        page = self.client.get(account_url())

        self.assertEqual(page.context["posts"], [])
        self.assertEqual([post["note_id"] for post in page.context["removed"]], [note_id])
        self.assertContains(page, 'value="restore"')
        self.assertEqual(page.context["figures"]["removed"], 1)
        self.assertContains(page, '<a href="#removed">1</a>', html=True)
        self.assertContains(page, 'id="removed"')

    def test_with_nothing_removed_the_count_says_none_and_leads_nowhere(self):
        a_peer_post(CAROL)

        page = self.client.get(account_url())

        self.assertEqual(page.context["figures"]["removed"], 0)
        self.assertContains(page, "Removed posts")
        self.assertNotContains(page, 'href="#removed"')


class BlockTests(AccountsTestCase):
    def test_limiting_then_suspending_is_logged_each_time(self):
        self.block(LIMIT, reason="Spam")
        answer = self.block(SUSPEND, reason="Spam")

        self.assertRedirects(answer, account_url())
        block = FediAccountBlock.objects.get()
        self.assertEqual((block.severity, block.handle), (SUSPEND, "@carol@bad.example"))
        limited = self.log(ModerationAction.Kind.ACCOUNT_LIMITED).get()
        self.assertEqual(limited.data, {"severity": "limit", "reason_changed": True})
        self.assertEqual(limited.target_ref, f"account:{CAROL}")
        self.assertEqual(limited.target_label, "@carol@bad.example")
        suspended = self.log(ModerationAction.Kind.ACCOUNT_SUSPENDED).get()
        self.assertEqual(suspended.data["severity"], ["limit", "suspend"])
        self.assertFalse(suspended.data["reason_changed"])
        self.assertEqual(suspended.by, self.mod)

    def test_a_block_asked_again_as_it_stands_changes_and_logs_nothing_and_says_so(self):
        self.block(LIMIT)

        again = self.client.post(
            account_url("moderation_remote_account_block"),
            {"severity": LIMIT, "reason": ""},
            follow=True,
        )

        self.assertContains(again, "Nothing changed")
        self.assertEqual(ModerationAction.objects.count(), 1)

    def test_the_form_asks_for_a_severity_and_keeps_its_reason_short(self):
        answer = self.client.post(account_url("moderation_remote_account_block"), {"reason": "x"})

        self.assertEqual(answer.status_code, 400)
        self.assertIn("severity", answer.context["form"].errors)
        self.assertFalse(FediAccountBlock.objects.exists())

    def test_the_form_is_filled_with_what_the_link_asked_for(self):
        page = self.client.get(account_url("moderation_remote_account_block") + "&severity=limit")

        self.assertEqual(page.context["form"].initial["severity"], LIMIT)

    def test_letting_an_account_back_asks_first_then_logs_it(self):
        self.block(LIMIT)

        asked = self.client.get(account_url("moderation_remote_account_unblock"))
        with self.captureOnCommitCallbacks(execute=True):
            done = self.client.post(account_url("moderation_remote_account_unblock"))

        self.assertEqual(asked.status_code, 200)
        self.assertRedirects(done, account_url())
        self.assertFalse(FediAccountBlock.objects.exists())
        self.assertEqual(self.log(ModerationAction.Kind.ACCOUNT_UNBLOCKED).count(), 1)
        again = self.client.post(account_url("moderation_remote_account_unblock"), follow=True)
        self.assertContains(again, "It was not kept away.")
        self.assertEqual(self.log(ModerationAction.Kind.ACCOUNT_UNBLOCKED).count(), 1)

    def test_a_limited_account_has_nothing_to_purge(self):
        self.block(LIMIT)

        asked = self.client.get(account_url("moderation_remote_account_purge"))
        with patch("moderation.tasks.purge_remote_account.delay") as delay:
            with self.captureOnCommitCallbacks(execute=True):
                done = self.client.post(account_url("moderation_remote_account_purge"), follow=True)

        self.assertEqual(asked.status_code, 404)
        self.assertContains(done, "Only a suspended account can be purged.")
        delay.assert_not_called()
        self.assertFalse(self.log(ModerationAction.Kind.ACCOUNT_PURGED).exists())

    def test_purging_a_suspended_account_is_logged_and_runs_once_committed(self):
        self.block(SUSPEND)

        asked = self.client.get(account_url("moderation_remote_account_purge"))
        with patch("moderation.tasks.purge_remote_account.delay") as delay:
            with self.captureOnCommitCallbacks(execute=False) as callbacks:
                self.client.post(account_url("moderation_remote_account_purge"))
            delay.assert_not_called()
            for callback in callbacks:
                callback()

        self.assertEqual(asked.status_code, 200)
        delay.assert_called_once_with(CAROL)
        line = self.log(ModerationAction.Kind.ACCOUNT_PURGED).get()
        self.assertEqual(line.target_ref, f"account:{CAROL}")

    def test_the_task_forgets_what_the_account_left(self):
        self.block(SUSPEND)
        a_peer_post(CAROL, words="Spoils everything")

        purge_remote_account(CAROL)

        self.assertFalse(FediRemoteActor.objects.filter(id=CAROL).exists())
        self.assertIsNotNone(FediAccountBlock.objects.get().purged_at)


def removal_url(note_id: str, address: str = CAROL) -> str:
    return f"{reverse('moderation_remote_account_post_remove')}?" + urlencode(
        {"id": address, "post": note_id}
    )


class PostTests(AccountsTestCase):
    def remove(self, note_id, note="", **kwargs):
        return self.client.post(removal_url(note_id), {"note": note}, **kwargs)

    def restore(self, note_id, **fields):
        return self.client.post(
            account_url("moderation_remote_account_post"),
            {"action": "restore", "note": note_id, **fields},
            follow=True,
        )

    def test_the_page_offers_to_remove_through_a_page_that_asks_first(self):
        note_id = a_peer_post(CAROL, words="Spoils everything")

        page = self.client.get(account_url())

        asked = f"id={quote(CAROL, safe='/')}&amp;post={quote(note_id, safe='/')}"
        self.assertContains(
            page, f'href="{reverse("moderation_remote_account_post_remove")}?{asked}"'
        )
        self.assertNotContains(page, 'value="remove"')

    def test_asking_quotes_the_post_and_removes_nothing(self):
        note_id = a_peer_post(CAROL, words="Spoils everything", url="https://bad.example/@carol/1")

        page = self.client.get(removal_url(note_id))

        self.assertContains(page, "Remove a post of @carol@bad.example")
        self.assertContains(page, "Spoils everything")
        self.assertContains(page, 'href="https://bad.example/@carol/1"')
        self.assertContains(page, "<time")
        self.assertContains(page, 'name="note"')
        self.assertFalse(FediRemovedPost.objects.exists())

    def test_removing_logs_the_note_and_offers_the_post_back_once(self):
        note_id = a_peer_post(CAROL, words="Spoils everything")

        answer = self.remove(note_id, note="  Spoiler without a warning ")

        self.assertRedirects(answer, account_url(), fetch_redirect_response=False)
        self.assertEqual(FediRemovedPost.objects.get().author_id, CAROL)
        line = self.log(ModerationAction.Kind.POST_REMOVED).get()
        self.assertEqual(line.target_ref, f"post:{note_id}")
        self.assertEqual(line.data, {"account": CAROL, "note": "Spoiler without a warning"})
        landed = self.client.get(answer["Location"])
        self.assertContains(landed, "out of sight for everybody here")
        self.assertContains(landed, f'<input type="hidden" name="note" value="{note_id}">', 3)
        self.assertContains(landed, "Note: Spoiler without a warning")
        again = self.client.get(answer["Location"])
        self.assertNotContains(again, "out of sight for everybody here")

    def test_without_a_note_the_line_carries_none(self):
        note_id = a_peer_post(CAROL)

        self.remove(note_id)

        self.assertEqual(
            self.log(ModerationAction.Kind.POST_REMOVED).get().data, {"account": CAROL}
        )

    def test_the_note_is_kept_short(self):
        note_id = a_peer_post(CAROL)

        answer = self.remove(note_id, note="x" * 2001)

        self.assertEqual(answer.status_code, 400)
        self.assertFalse(FediRemovedPost.objects.exists())

    def test_the_post_offered_back_is_restored_and_logged(self):
        note_id = a_peer_post(CAROL, words="Spoils everything")
        self.remove(note_id)

        restored = self.restore(note_id)

        self.assertRedirects(restored, account_url() + "#posts")
        self.assertContains(restored, "can be seen again")
        self.assertNotContains(restored, "out of sight for everybody here")
        self.assertFalse(FediRemovedPost.objects.exists())
        self.assertEqual(
            self.log(ModerationAction.Kind.POST_RESTORED).get().data, {"account": CAROL}
        )

    def test_the_post_is_offered_back_on_its_own_account_page_only(self):
        note_id = a_peer_post(CAROL)
        answer = self.remove(note_id)

        elsewhere = self.client.get(account_url(address=DAN))
        back_home = self.client.get(answer["Location"])

        self.assertNotContains(elsewhere, "out of sight for everybody here")
        self.assertNotContains(back_home, "out of sight for everybody here")

    def test_a_post_restored_elsewhere_meanwhile_is_not_offered_back(self):
        note_id = a_peer_post(CAROL)
        answer = self.remove(note_id)
        FediRemovedPost.objects.all().delete()

        landed = self.client.get(answer["Location"])

        self.assertNotContains(landed, "out of sight for everybody here")

    def test_an_answer_is_removed_like_a_post(self):
        reply = FediReply.objects.create(
            parent_note_id="https://example.com/notes/1",
            ap_id="https://bad.example/notes/answer",
            author_actor_id=CAROL,
            content_html="<p>An answer</p>",
            published=timezone.now(),
        )

        self.assertContains(self.client.get(removal_url(reply.ap_id)), "An answer")
        self.remove(reply.ap_id)

        self.assertEqual(FediRemovedPost.objects.get().note_id, reply.ap_id)
        self.assertEqual(self.log(ModerationAction.Kind.POST_REMOVED).count(), 1)
        self.assertEqual(self.client.get(account_url()).context["answers"], [])

    def test_a_post_of_somebody_else_or_unheld_is_a_404(self):
        theirs = a_peer_post(DAN, words="Not Carol's")

        for note_id in (theirs, "https://bad.example/notes/none", ""):
            with self.subTest(note_id=note_id):
                self.assertEqual(self.client.get(removal_url(note_id)).status_code, 404)
                self.assertEqual(self.remove(note_id).status_code, 404)
        self.assertFalse(FediRemovedPost.objects.exists())

    def test_a_post_already_removed_is_not_asked_about_again(self):
        note_id = a_peer_post(CAROL)
        self.remove(note_id)

        for answer in (
            self.client.get(removal_url(note_id), follow=True),
            self.remove(note_id, follow=True),
        ):
            with self.subTest(method=answer.request["REQUEST_METHOD"]):
                self.assertRedirects(answer, account_url() + "#removed")
                self.assertContains(answer, "already out of sight")
        self.assertEqual(self.log(ModerationAction.Kind.POST_REMOVED).count(), 1)

    def test_restoring_what_was_not_removed_says_so_and_logs_nothing(self):
        note_id = a_peer_post(CAROL)

        said = self.restore(note_id)

        self.assertContains(said, "was not removed")
        self.assertFalse(self.log(ModerationAction.Kind.POST_RESTORED).exists())

    def test_removing_through_the_restore_address_is_a_404(self):
        note_id = a_peer_post(CAROL)
        for action in ("remove", "x"):
            with self.subTest(action=action):
                self.assertEqual(
                    self.client.post(
                        account_url("moderation_remote_account_post"),
                        {"action": action, "note": note_id},
                    ).status_code,
                    404,
                )
        self.assertFalse(FediRemovedPost.objects.exists())

    def test_a_restore_goes_back_to_a_page_of_this_area_only(self):
        note_id = a_peer_post(CAROL)
        log = reverse("moderation_log") + "?group=accounts"
        for back, lands in (
            (log, log),
            ("https://evil.example/moderation/", account_url() + "#posts"),
            ("//evil.example/moderation/", account_url() + "#posts"),
            ("/users/carol", account_url() + "#posts"),
            ("/moderation/../users/carol", account_url() + "#posts"),
            ("/moderation/%2E%2e/users/carol", account_url() + "#posts"),
            ("/moderation/..\\users/carol", account_url() + "#posts"),
            ("/moderation/./log/", account_url() + "#posts"),
        ):
            with self.subTest(back=back):
                self.remove(note_id)
                answer = self.client.post(
                    account_url("moderation_remote_account_post"),
                    {"action": "restore", "note": note_id, "back": back},
                )
                self.assertRedirects(answer, lands, fetch_redirect_response=False)


class NoteTests(AccountsTestCase):
    def test_a_note_is_kept_on_the_address_and_shown_on_the_page(self):
        answer = self.client.post(
            account_url("moderation_remote_account_note"), {"text": "Watch this one"}
        )

        self.assertRedirects(answer, account_url() + "#notes", fetch_redirect_response=False)
        self.assertEqual(AccountNote.objects.get().actor_id, CAROL)
        self.assertContains(self.client.get(account_url()), "Watch this one")

    def test_a_note_on_an_account_of_a_host_with_an_underscore_is_kept(self):
        address = "https://my_host.example/users/x"
        FediRemoteActor.objects.create(id=address, username="x", host="my_host.example")

        answer = self.client.post(
            account_url("moderation_remote_account_note", address), {"text": "Watch this one"}
        )

        self.assertEqual(answer.status_code, 302)
        self.assertEqual(AccountNote.objects.get().actor_id, address)

    def test_an_empty_note_is_refused(self):
        answer = self.client.post(account_url("moderation_remote_account_note"), {"text": " "})

        self.assertEqual(answer.status_code, 400)
        self.assertFalse(AccountNote.objects.exists())


class ReportPageTests(AccountsTestCase):
    def setUp(self):
        super().setUp()
        self.noted = a_peer_post(CAROL, words="Spoils everything")
        self.other = a_peer_post(CAROL, words="Also bad")
        self.report = file_report(
            reporter=a_member("alice"), account=CAROL, posts=[self.noted, "https://bad.example/n/0"]
        )

    def act(self, report=None, **fields):
        report = report or self.report
        return self.client.post(reverse("moderation_report_account", args=[report.pk]), fields)

    def test_the_page_offers_the_actions_and_a_link_to_the_account(self):
        page = self.client.get(reverse("moderation_report", args=[self.report.pk]))

        self.assertContains(page, 'value="limit"')
        self.assertContains(page, 'value="suspend"')
        self.assertContains(page, 'value="remove_posts"')
        self.assertContains(page, "Moderate this account")
        self.assertContains(page, linked())

    def test_without_the_capability_the_page_offers_nothing_and_the_action_is_refused(self):
        reports_only = staff("reports", a_role("Reports", 4, Capability.MANAGE_REPORTS))
        self.client.force_login(reports_only)

        page = self.client.get(reverse("moderation_report", args=[self.report.pk]))
        answer = self.act(action="suspend")

        self.assertNotContains(page, 'value="suspend"')
        self.assertNotContains(page, "Moderate this account")
        self.assertEqual(answer.status_code, 403)
        self.assertFalse(FediAccountBlock.objects.exists())

    def test_limiting_from_the_report_is_logged_with_it_and_offers_to_close_it(self):
        with self.captureOnCommitCallbacks(execute=True):
            answer = self.act(action="limit", reason="Spam")

        done = reverse("moderation_report", args=[self.report.pk]) + "?acted=1"
        self.assertRedirects(answer, done, fetch_redirect_response=False)
        line = self.log(ModerationAction.Kind.ACCOUNT_LIMITED).get()
        self.assertEqual(line.data["report"], self.report.pk)
        self.assertEqual(FediAccountBlock.objects.get().reason, "Spam")
        self.report.refresh_from_db()
        self.assertTrue(self.report.is_open)

        page = self.client.get(done)

        self.assertContains(page, "An action was taken on this account")
        self.assertEqual(page.context["close_form"].initial["outcome"], ReportOutcome.ACTION_TAKEN)
        self.assertContains(page, "Report #")
        self.assertEqual(len(page.context["history"]), 1)

    def test_suspending_from_the_report_is_logged_with_it(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.act(action="suspend")

        line = self.log(ModerationAction.Kind.ACCOUNT_SUSPENDED).get()
        self.assertEqual(line.data["report"], self.report.pk)
        self.assertEqual(FediAccountBlock.objects.get().severity, SUSPEND)

    def test_the_page_does_not_preselect_an_outcome_unless_an_action_was_taken(self):
        page = self.client.get(reverse("moderation_report", args=[self.report.pk]))

        self.assertIsNone(page.context["close_form"].initial.get("outcome"))
        self.assertNotContains(page, "An action was taken on this account")

    def test_removing_the_reported_posts_removes_those_held_and_logs_each_with_the_report(self):
        answer = self.act(action="remove_posts")

        self.assertEqual(answer.status_code, 302)
        self.assertIn("acted=1", answer["Location"])
        self.assertEqual(
            list(FediRemovedPost.objects.values_list("note_id", flat=True)), [self.noted]
        )
        line = self.log(ModerationAction.Kind.POST_REMOVED).get()
        self.assertEqual(line.data, {"account": CAROL, "report": self.report.pk})
        self.assertTrue(FediReport.objects.get(pk=self.report.pk).is_open)

    def test_removing_the_posts_a_report_keeps_as_minted_with_a_trailing_slash_removes_them(self):
        minted = "https://eggplant.example/review/abc/"
        a_peer_post(CAROL, note_id=minted, words="Spoils everything")
        report = file_report(reporter=a_member("bob"), account=CAROL, posts=[minted])

        page = self.client.get(reverse("moderation_report", args=[report.pk]))
        answer = self.act(report, action="remove_posts")

        self.assertEqual(page.context["held_reported"], 1)
        self.assertIn("acted=1", answer["Location"])
        self.assertEqual(
            list(FediRemovedPost.objects.values_list("note_id", flat=True)),
            ["https://eggplant.example/review/abc"],
        )

    def test_acting_from_the_report_with_its_note_box_empty_keeps_the_note_the_block_has(self):
        self.block(SUSPEND, reason="spam wave")
        logged = ModerationAction.objects.count()

        answer = self.act(action="suspend", reason="")

        self.assertNotIn("acted", answer["Location"])
        self.assertEqual(FediAccountBlock.objects.get().reason, "spam wave")
        self.assertEqual(ModerationAction.objects.count(), logged)

    def test_an_action_that_changes_nothing_says_so_and_offers_nothing(self):
        self.act(action="remove_posts")

        again = self.act(action="remove_posts")

        self.assertNotIn("acted", again["Location"])
        self.assertEqual(self.log(ModerationAction.Kind.POST_REMOVED).count(), 1)

    def test_a_report_about_an_account_of_this_server_has_no_such_actions(self):
        mine = file_report(reporter=a_member("bob"), account="https://example.com/users/mod")

        self.assertEqual(self.act(report=mine, action="suspend").status_code, 404)

    def test_an_unknown_action_is_a_404(self):
        self.assertEqual(self.act(action="delete").status_code, 404)


class LogTests(AccountsTestCase):
    def test_each_kind_reads_as_a_sentence_and_links_to_the_account(self):
        note_id = a_peer_post(CAROL)
        self.block(LIMIT)
        self.block(SUSPEND)
        self.client.post(removal_url(note_id))
        self.client.post(
            account_url("moderation_remote_account_post"), {"action": "restore", "note": note_id}
        )
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(account_url("moderation_remote_account_purge"))
            self.client.post(account_url("moderation_remote_account_unblock"))

        page = self.client.get(reverse("moderation_log"), {"group": "accounts"})

        for said in (
            "limited <strong>@carol@bad.example</strong>",
            "suspended <strong>@carol@bad.example</strong>",
            "let <strong>@carol@bad.example</strong> back",
            "purged what <strong>@carol@bad.example</strong> left here",
            "removed a post of <strong>@carol@bad.example</strong>",
            "restored a post of <strong>@carol@bad.example</strong>",
        ):
            with self.subTest(said=said):
                self.assertContains(page, said)
        self.assertContains(page, linked(), count=6)
        self.assertContains(page, "What it does: Limit → Suspend")

    def test_a_removed_post_line_leads_to_the_post_and_offers_it_back_while_removed(self):
        note_id = a_peer_post(CAROL, words="Spoils everything", url="https://bad.example/@carol/1")
        self.client.post(removal_url(note_id), {"note": "Spoiler"})
        log = reverse("moderation_log")

        page = self.client.get(log, {"group": "accounts"})

        self.assertContains(page, 'href="https://bad.example/@carol/1"')
        self.assertContains(page, f'href="{linked()}#removed"')
        self.assertContains(page, 'value="restore"')
        self.assertContains(page, 'name="back" value="/moderation/log/?group=accounts"')
        self.assertContains(page, "Note: Spoiler")
        account = self.client.get(account_url())
        self.assertContains(account, 'href="https://bad.example/@carol/1"', count=2)

        restored = self.client.post(
            account_url("moderation_remote_account_post"),
            {"action": "restore", "note": note_id, "back": f"{log}?group=accounts"},
            follow=True,
        )

        self.assertRedirects(restored, f"{log}?group=accounts")
        self.assertNotContains(restored, 'value="restore"')
        self.assertNotContains(restored, f'href="{linked()}#removed"')
        self.assertContains(restored, 'href="https://bad.example/@carol/1"', count=2)

    def test_reading_the_log_costs_the_same_however_many_posts_it_names(self):
        def lines_cost():
            with CaptureQueriesContext(connection) as queries:
                self.client.get(reverse("moderation_log"))
            return len(queries)

        self.client.post(removal_url(a_peer_post(CAROL)))
        lines_cost()  # Fills the caches every page reads.
        one = lines_cost()
        for _ in range(4):
            self.client.post(removal_url(a_peer_post(CAROL)))

        self.assertEqual(lines_cost(), one)

    def test_without_the_capability_a_line_offers_nothing_back(self):
        note_id = a_peer_post(CAROL)
        self.client.post(removal_url(note_id))
        self.client.force_login(staff("reader", a_role("Readers", 5, Capability.VIEW_AUDIT_LOG)))

        page = self.client.get(reverse("moderation_log"))

        self.assertContains(page, "removed a post of")
        self.assertNotContains(page, 'value="restore"')

    def test_posts_removed_from_a_report_are_offered_back_from_its_page(self):
        note_id = a_peer_post(CAROL, words="Spoils everything")
        report = file_report(reporter=a_member("alice"), account=CAROL, posts=[note_id])
        self.client.post(
            reverse("moderation_report_account", args=[report.pk]), {"action": "remove_posts"}
        )
        page_url = reverse("moderation_report", args=[report.pk])

        page = self.client.get(page_url)

        self.assertContains(page, 'value="restore"')
        self.assertContains(page, f'name="back" value="{page_url}"')

    def test_only_the_removal_in_force_offers_the_post_back(self):
        note_id = a_peer_post(CAROL)
        self.client.post(removal_url(note_id))
        self.client.post(
            account_url("moderation_remote_account_post"), {"action": "restore", "note": note_id}
        )
        self.client.post(removal_url(note_id))

        page = self.client.get(reverse("moderation_log"))
        lines = {line.pk: line.post_restorable for line in page.context["lines"]}

        last = self.log(ModerationAction.Kind.POST_REMOVED).latest("pk").pk
        self.assertEqual([pk for pk, offered in lines.items() if offered], [last])
        self.assertContains(page, 'value="restore"', count=1)

    def test_a_post_named_by_a_cut_ref_is_neither_linked_nor_offered_back(self):
        note_id = "https://bad.example/" + "n" * 480
        a_peer_post(CAROL, note_id=note_id)
        self.client.post(removal_url(note_id))

        page = self.client.get(reverse("moderation_log"))

        line = page.context["lines"][0]
        self.assertEqual(len(line.target_ref), 500)
        self.assertEqual((line.post_id, line.post_url, line.post_restorable), ("", "", False))
        self.assertNotContains(page, 'value="restore"')

    def test_a_post_whose_page_is_no_address_is_linked_by_its_own(self):
        note_id = a_peer_post(CAROL, url=["https://bad.example/@carol/1"])
        self.client.post(removal_url(note_id))

        page = self.client.get(reverse("moderation_log"))

        self.assertEqual(page.context["lines"][0].post_url, note_id)
