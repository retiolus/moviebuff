"""A stranger's mention that looks like spam waits for a moderator before anyone hears of it.

Held, a note is nothing: not kept, not told to the members it names. Let
through, it is taken in as if it had never been held; turned away, it never is.
"""

import json
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection
from django.test import RequestFactory, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from fedi.models import (
    FediActivity,
    FediFollowing,
    FediInboxActivity,
    FediRemoteActor,
    FediReply,
    FediSpamSettings,
)
from fedi.services.spam import held_for, reject_held, release_held
from fedi.tasks import forget_held_mentions, process_inbox_activity, take_released
from fedi.tests.fakes import A_SIGNATURE
from fedi.views import inbox, shared_inbox
from notifications.models import Notification

AP_CT = 'application/ld+json; profile="https://www.w3.org/ns/activitystreams"'
PUBLIC = "https://www.w3.org/ns/activitystreams#Public"
STRANGER = "https://spam.example/users/seller"
NOTE_ID = "https://example.com/notes/11111111-2222-3333-4444-555555555555"
SIGNER = {
    "id": STRANGER,
    "preferredUsername": "seller",
    "name": "Seller",
    "url": "https://spam.example/@seller",
    "inbox": f"{STRANGER}/inbox",
}


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class MentionSpamTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.members = {}
        for name in ("alice", "bob", "carol", "dave"):
            user = get_user_model().objects.create_user(username=name, password="pwd")
            profile = user.userprofile
            profile.fedi_enabled = True
            profile.save()
            self.members[name] = user
        self.alice = self.members["alice"]
        self.note = FediActivity.objects.create(
            actor=self.alice.fediactor,
            ap_id="https://example.com/activity/1",
            type="Create",
            visibility="public",
            payload={
                "id": "https://example.com/activity/1",
                "type": "Create",
                "actor": self.alice.fediactor.actor_id,
                "object": {"id": NOTE_ID, "type": "Note", "content": "Watched a movie."},
            },
        )

    def actor_of(self, name):
        return self.members[name].fediactor.actor_id

    # --- What arrives -----------------------------------------------------------

    def mention(self, n, *names, content="<p>hello</p>", kind="Create", reply_to=None):
        named = [self.actor_of(name) for name in names]
        note = {
            "id": f"https://spam.example/notes/{n}",
            "type": "Note",
            "attributedTo": STRANGER,
            "content": content,
            "published": "2026-11-09T10:00:00Z",
            "to": named,
            "cc": [PUBLIC],
            "tag": [{"type": "Mention", "href": href, "name": "@x"} for href in named],
        }
        if reply_to:
            note["inReplyTo"] = reply_to
        return {
            "id": f"https://spam.example/notes/{n}/{kind.lower()}",
            "type": kind,
            "actor": STRANGER,
            "to": named,
            "cc": [PUBLIC],
            "object": note,
        }

    def deletion(self, n):
        note_id = f"https://spam.example/notes/{n}"
        return {
            "id": f"{note_id}#delete",
            "type": "Delete",
            "actor": STRANGER,
            "object": {"id": note_id, "type": "Tombstone"},
        }

    def deliver(self, activity, to="alice"):
        req = RequestFactory().post(
            f"/users/{to}/inbox",
            json.dumps(activity),
            content_type=AP_CT,
            HTTP_SIGNATURE=A_SIGNATURE,
        )
        with (
            patch("fedi.tasks.verify_http_signature", return_value=(SIGNER, f"{STRANGER}#k")),
            patch("fedi.views.process_inbox_activity.delay") as queued,
        ):
            queued.side_effect = lambda rec_id: process_inbox_activity(rec_id)
            return inbox(req, to)

    def screen(self, **fields):
        FediSpamSettings.objects.update_or_create(pk=1, defaults=fields)

    def release(self, rec):
        with self.captureOnCommitCallbacks(execute=True):
            return release_held(rec)

    def held(self):
        return FediInboxActivity.objects.filter(status=FediInboxActivity.HELD).order_by("pk")

    def mentions_told(self, user=None):
        return Notification.objects.filter(recipient=user or self.alice, kind=Notification.MENTION)

    # --- What is held -----------------------------------------------------------

    def test_a_stranger_naming_three_members_is_held_and_nobody_is_told(self):
        self.deliver(self.mention(1, "alice", "bob", "carol"))

        rec = self.held().get()
        self.assertEqual(rec.held_reasons, ["mentions"])
        self.assertEqual(rec.held_actor["id"], STRANGER)
        self.assertFalse(Notification.objects.exists())

    def test_naming_fewer_members_than_the_setting_goes_through(self):
        self.deliver(self.mention(1, "alice", "bob"))

        self.assertFalse(self.held().exists())
        self.assertEqual(self.mentions_told().count(), 1)

    def test_the_count_is_the_moderators_to_set(self):
        self.screen(min_mentions=2)

        self.deliver(self.mention(1, "alice", "bob"))

        self.assertEqual(self.held().get().held_reasons, ["mentions"])

    def test_accounts_that_are_not_members_here_are_not_counted(self):
        activity = self.mention(1, "alice")
        activity["object"]["tag"] += [
            {"type": "Mention", "href": f"https://example.com/users/ghost{n}"} for n in range(5)
        ]

        self.deliver(activity)

        self.assertFalse(self.held().exists())

    def test_a_listed_word_holds_the_note_whatever_its_case(self):
        self.screen(keywords="cheap pills\n\n  Crypto Giveaway  \n")

        self.deliver(self.mention(1, "alice", content="<p>Big CRYPTO giveaway today</p>"))

        self.assertEqual(self.held().get().held_reasons, ["keyword"])
        self.assertFalse(self.mentions_told().exists())

    def test_a_link_from_an_account_never_seen_here_is_held(self):
        content = '<p><a href="https://shop.example/buy">deal</a></p>'

        self.deliver(self.mention(1, "alice", content=content))

        self.assertEqual(self.held().get().held_reasons, ["new_account"])

    def test_a_bare_address_is_a_link_too(self):
        self.deliver(self.mention(1, "alice", content="<p>see www.shop.example now</p>"))

        self.assertEqual(self.held().get().held_reasons, ["new_account"])

    def test_the_mention_itself_is_not_a_link(self):
        alice = self.actor_of("alice")
        content = (
            f'<p><span class="h-card"><a href="{alice}" class="u-url mention">@alice</a>'
            '</span> <a href="https://example.com/tags/film" class="mention hashtag">#film</a>'
            ' and <a href="https://example.com/movies/1">a film here</a></p>'
        )

        self.deliver(self.mention(1, "alice", content=content))

        self.assertFalse(self.held().exists())
        self.assertEqual(self.mentions_told().count(), 1)

    def test_a_mention_of_an_account_known_here_is_not_a_link(self):
        bob = "https://peer.example/users/bob"
        FediRemoteActor.objects.create(
            id=bob, username="bob", host="peer.example", profile_url="https://peer.example/@bob"
        )
        activity = self.mention(
            1,
            "alice",
            content='<p><a href="https://peer.example/@bob" class="u-url mention">@bob</a></p>',
        )
        activity["object"]["tag"].append({"type": "Mention", "href": bob, "name": "@bob"})

        self.deliver(activity)

        self.assertFalse(self.held().exists())

    def test_a_strangers_own_hashtags_and_mentions_on_servers_known_here_are_not_links(self):
        FediRemoteActor.objects.create(
            id="https://peer.example/users/dan", username="dan", host="peer.example"
        )
        activity = self.mention(
            1,
            "alice",
            content=(
                '<p><a href="https://spam.example/tags/film" class="mention hashtag">#film</a> '
                '<a href="https://peer.example/@carol" class="u-url mention">@carol</a></p>'
            ),
        )
        activity["object"]["tag"] += [
            {"type": "Hashtag", "href": "https://spam.example/tags/film", "name": "#film"},
            {
                "type": "Mention",
                "href": "https://peer.example/users/carol",
                "name": "@carol@peer.example",
            },
        ]

        self.deliver(activity)

        self.assertFalse(self.held().exists())
        self.assertEqual(self.mentions_told().count(), 1)

    def test_a_profile_on_a_server_nobody_here_knows_is_still_a_link(self):
        activity = self.mention(
            1,
            "alice",
            content='<p><a href="https://pills.example/@buy" class="u-url mention">@buy</a></p>',
        )
        activity["object"]["tag"].append(
            {"type": "Mention", "href": "https://pills.example/users/buy", "name": "@buy"}
        )

        self.deliver(activity)

        self.assertEqual(self.held().get().held_reasons, ["new_account"])

    def test_a_link_dressed_as_a_mention_or_a_hashtag_is_still_a_link(self):
        shop = "https://pills.example/buy"
        dressed = {
            "a mention's class": ([], f'<a class="mention" href="{shop}">Click here</a>'),
            "a hashtag's class": ([], f'<a class="mention hashtag" href="{shop}">#deal</a>'),
            "a Hashtag tag": (
                [{"type": "Hashtag", "href": shop, "name": "#deal"}],
                f'<a href="{shop}">#deal</a>',
            ),
            "a Mention tag of nobody known": (
                [{"type": "Mention", "href": shop, "name": "@deal"}],
                f'<a class="u-url mention" href="{shop}">@deal</a>',
            ),
            "a hashtag of another server": (
                [],
                '<a class="mention hashtag" href="https://spam.example/tags/film">#film</a>',
            ),
        }
        for n, (label, (tags, content)) in enumerate(dressed.items()):
            with self.subTest(label):
                activity = self.mention(n, "alice", content=f"<p>{content}</p>")
                activity["object"]["tag"] += tags

                self.deliver(activity)

                rec = self.held().get(body__contains=f"/notes/{n}/create")
                self.assertEqual(rec.held_reasons, ["new_account"])

    def test_a_link_no_parser_can_read_is_a_link_not_a_failure(self):
        self.deliver(self.mention(1, "alice", content='<p><a href="https://[x">x</a></p>'))

        rec = FediInboxActivity.objects.get()
        self.assertEqual(rec.status, FediInboxActivity.HELD)
        self.assertEqual(rec.held_reasons, ["new_account"])
        self.assertEqual(rec.retry_count, 0)

    def test_a_listed_word_is_matched_as_the_note_shows_it(self):
        self.screen(keywords="casino\ncheap pills")
        shown = {
            "an entity": "<p>ca&#115;ino night</p>",
            "an empty tag": "<p>ca<b></b>sino night</p>",
            "a character drawn as nothing": "<p>cas\u200bino night</p>",
            "a line break": "<p>cheap<br>pills</p>",
            "an entity escaped twice": "<p>ca&amp;#115;ino night</p>",
        }
        for n, (label, content) in enumerate(shown.items()):
            with self.subTest(label):
                self.deliver(self.mention(n, "alice", content=content))

                rec = self.held().get(body__contains=f"/notes/{n}/create")
                self.assertEqual(rec.held_reasons, ["keyword"])

    def test_a_listed_word_only_the_markup_holds_does_not_hold(self):
        self.screen(keywords="card\nfollow\nmention")
        alice = self.actor_of("alice")
        content = (
            f'<p><span class="h-card"><a href="{alice}" class="u-url mention" '
            'rel="nofollow noopener">@alice</a></span> nice to meet you</p>'
        )

        self.deliver(self.mention(1, "alice", content=content))

        self.assertFalse(self.held().exists())
        self.assertEqual(self.mentions_told().count(), 1)

    def test_a_listed_word_in_where_a_link_leads_holds_too(self):
        self.screen(keywords="pills.example")
        FediRemoteActor.objects.create(id=STRANGER, username="seller", host="spam.example")
        FediRemoteActor.objects.filter(id=STRANGER).update(
            created_at=timezone.now() - timedelta(days=30)
        )

        self.deliver(
            self.mention(1, "alice", content='<p><a href="https://pills.example/x">here</a></p>')
        )

        self.assertEqual(self.held().get().held_reasons, ["keyword"])

    def test_screening_reads_no_held_body_however_many_are_held(self):
        self.deliver(self.mention(7, "alice", "bob", "carol"))
        wave = self.held().get()
        FediInboxActivity.objects.bulk_create(
            FediInboxActivity(
                actor=self.members[name].fediactor,
                body=json.dumps(self.mention(n, "alice", "bob", "carol")),
                status=FediInboxActivity.HELD,
                held_reasons=["mentions"],
                held_actor=wave.held_actor,
                held_note_id=f"https://spam.example/notes/{n}",
                held_sender=wave.held_sender,
            )
            for n in range(100)
            for name in ("alice", "bob")
        )
        activity = self.mention(7, "alice", content="<p>edited</p>", kind="Update")
        fresh = self.mention(500, "alice", content='<p><a href="https://shop.example">x</a></p>')

        with CaptureQueriesContext(connection) as edit:
            edited = held_for(
                activity, activity["object"], recipient=self.actor_of("alice"), sender=STRANGER
            )
        with self.assertNumQueries(6), CaptureQueriesContext(connection) as new:
            screened = held_for(
                fresh, fresh["object"], recipient=self.actor_of("alice"), sender=STRANGER
            )

        self.assertEqual(edited, ["mentions"])
        self.assertEqual(len(edit.captured_queries), 1)
        self.assertEqual(screened, ["new_account"])
        for query in [*edit.captured_queries, *new.captured_queries]:
            self.assertNotIn('"body"', query["sql"])
            self.assertNotIn("notifications_notification", query["sql"])

    def test_a_link_from_an_account_known_here_for_long_goes_through(self):
        known = FediRemoteActor.objects.create(id=STRANGER, username="seller", host="spam.example")
        FediRemoteActor.objects.filter(pk=known.pk).update(
            created_at=timezone.now() - timedelta(hours=25)
        )
        content = '<p><a href="https://shop.example/buy">deal</a></p>'

        self.deliver(self.mention(1, "alice", content=content))

        self.assertFalse(self.held().exists())

    def test_an_account_first_seen_within_the_window_is_still_new(self):
        FediRemoteActor.objects.create(id=STRANGER, username="seller", host="spam.example")
        content = '<p><a href="https://shop.example/buy">deal</a></p>'

        self.deliver(self.mention(1, "alice", content=content))

        self.assertEqual(self.held().get().held_reasons, ["new_account"])

    def test_every_reason_that_holds_is_given(self):
        self.screen(keywords="deal")
        content = '<p><a href="https://shop.example/buy">deal</a></p>'

        self.deliver(self.mention(1, "alice", "bob", "carol", content=content))

        self.assertEqual(self.held().get().held_reasons, ["mentions", "keyword", "new_account"])

    def test_an_answer_to_a_members_note_is_screened_too(self):
        self.deliver(self.mention(1, "alice", "bob", "carol", reply_to=NOTE_ID))

        self.assertTrue(self.held().exists())
        self.assertFalse(FediReply.objects.exists())
        self.assertFalse(Notification.objects.exists())

    def test_an_account_somebody_here_follows_is_never_held(self):
        FediFollowing.objects.create(
            actor=self.members["dave"].fediactor,
            remote_actor_id=STRANGER,
            state=FediFollowing.ACCEPTED,
            follow_ap_id="https://example.com/users/dave/follows/1",
        )

        with patch("fedi.tasks.record_remote_activity") as recorded:
            self.deliver(self.mention(1, "alice", "bob", "carol"))

        self.assertFalse(self.held().exists())
        self.assertEqual(self.mentions_told().count(), 1)
        recorded.assert_called_once()

    def test_nothing_is_held_while_the_filter_is_off(self):
        self.screen(enabled=False, keywords="hello")

        self.deliver(self.mention(1, "alice", "bob", "carol"))

        self.assertFalse(self.held().exists())
        self.assertEqual(self.mentions_told().count(), 1)

    def test_one_delivery_to_the_server_is_held_for_every_member_it_reaches(self):
        activity = self.mention(1, "alice", "bob", "carol")
        req = RequestFactory().post(
            "/inbox", json.dumps(activity), content_type=AP_CT, HTTP_SIGNATURE=A_SIGNATURE
        )
        with (
            patch("fedi.tasks.verify_http_signature", return_value=(SIGNER, f"{STRANGER}#k")),
            patch("fedi.views.process_inbox_activity.delay") as queued,
        ):
            queued.side_effect = lambda rec_id: process_inbox_activity(rec_id)
            shared_inbox(req)

        self.assertEqual(self.held().count(), 3)
        self.assertFalse(Notification.objects.exists())

    # --- Released ---------------------------------------------------------------

    def test_a_released_mention_is_told_as_if_it_had_never_been_held(self):
        self.deliver(self.mention(1, "alice", "bob", "carol"))
        rec = self.held().get()

        self.assertTrue(self.release(rec))

        rec.refresh_from_db()
        self.assertEqual(rec.status, FediInboxActivity.PROCESSED)
        told = self.mentions_told().get()
        self.assertEqual(told.actor_id, STRANGER)
        self.assertEqual(told.object_id, "https://spam.example/notes/1")
        self.assertEqual(told.subject_text, "hello")

        self.screen(enabled=False)
        self.deliver(self.mention(2, "alice", "bob", "carol"))
        unheld = self.mentions_told().get(object_id="https://spam.example/notes/2")
        for field in ("kind", "actor_id", "actor_name", "actor_handle", "subject_text"):
            self.assertEqual(getattr(told, field), getattr(unheld, field), field)

    def test_a_released_answer_stored_meanwhile_by_another_path_is_still_told(self):
        self.deliver(self.mention(1, "alice", "bob", "carol", reply_to=NOTE_ID))
        FediReply.objects.create(
            ap_id="https://spam.example/notes/1",
            parent=self.note,
            parent_note_id=NOTE_ID,
            in_reply_to=NOTE_ID,
            depth=1,
            author_actor_id=STRANGER,
            content_html="<p>hello</p>",
            published=timezone.now(),
        )

        self.release(self.held().get())

        told = Notification.objects.filter(recipient=self.alice, kind=Notification.REPLY)
        self.assertEqual(told.count(), 1)
        self.assertEqual(told.get().ap_id, "https://spam.example/notes/1")

    def test_a_released_answer_is_kept_under_the_note_and_told(self):
        self.deliver(self.mention(1, "alice", "bob", "carol", reply_to=NOTE_ID))

        self.release(self.held().get())

        reply = FediReply.objects.get()
        self.assertEqual(reply.parent_note_id, NOTE_ID)
        self.assertEqual(reply.author_display_name, "Seller")
        self.assertTrue(
            Notification.objects.filter(recipient=self.alice, kind=Notification.REPLY).exists()
        )

    def test_releasing_twice_tells_once(self):
        self.deliver(self.mention(1, "alice", "bob", "carol"))
        rec = self.held().get()

        self.assertTrue(self.release(rec))
        self.assertFalse(self.release(rec))
        take_released(rec.pk)

        self.assertEqual(self.mentions_told().count(), 1)

    def test_a_released_row_is_taken_in_once_however_often_it_is_queued(self):
        self.deliver(self.mention(1, "alice", "bob", "carol"))
        rec = self.held().get()
        with patch("fedi.services.spam._queue_take"):
            self.release(rec)

        self.assertTrue(take_released(rec.pk))
        self.assertFalse(take_released(rec.pk))

        self.assertEqual(self.mentions_told().count(), 1)

    def test_a_sender_suspended_while_held_is_not_taken_in_on_release(self):
        self.deliver(self.mention(1, "alice", "bob", "carol"))
        rec = self.held().get()

        with patch("fedi.tasks.is_suspended", return_value=True):
            self.release(rec)

        rec.refresh_from_db()
        self.assertEqual(rec.status, FediInboxActivity.PROCESSED)
        self.assertFalse(Notification.objects.exists())

    # --- Rejected ---------------------------------------------------------------

    def test_a_rejected_mention_is_never_taken_in(self):
        self.deliver(self.mention(1, "alice", "bob", "carol"))
        rec = self.held().get()

        self.assertTrue(reject_held(rec))
        self.assertFalse(self.release(rec))
        self.assertFalse(reject_held(rec))

        rec.refresh_from_db()
        self.assertEqual(rec.status, FediInboxActivity.REJECTED)
        self.assertFalse(Notification.objects.exists())

    def test_the_inbox_task_handed_back_again_leaves_a_decided_row_alone(self):
        self.screen(min_mentions=1)
        self.deliver(self.mention(1, "alice"))
        rec = self.held().get()
        reject_held(rec)
        self.screen(enabled=False)

        with patch("fedi.tasks.verify_http_signature", return_value=(SIGNER, f"{STRANGER}#k")):
            process_inbox_activity(rec.pk)

        rec.refresh_from_db()
        self.assertEqual(rec.status, FediInboxActivity.REJECTED)
        self.assertFalse(Notification.objects.exists())

    # --- Edited, deleted --------------------------------------------------------

    def test_an_edit_of_a_held_note_is_held_with_it_whatever_it_says(self):
        self.deliver(self.mention(1, "alice", "bob", "carol", reply_to=NOTE_ID))
        edit = self.mention(1, "alice", content="<p>innocent</p>", kind="Update", reply_to=NOTE_ID)

        self.deliver(edit)

        rows = list(self.held())
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1].held_reasons, ["mentions"])
        self.assertFalse(FediReply.objects.exists())

    def test_released_together_the_edit_lands_on_the_note_and_nobody_is_told_twice(self):
        self.deliver(self.mention(1, "alice", "bob", "carol", reply_to=NOTE_ID))
        self.deliver(
            self.mention(1, "alice", content="<p>edited</p>", kind="Update", reply_to=NOTE_ID)
        )
        create, update = self.held()

        # The edit first, as a queue may run them: the note still goes in first.
        with self.captureOnCommitCallbacks(execute=True):
            release_held(update)
            release_held(create)

        reply = FediReply.objects.get()
        self.assertIn("edited", reply.content_html)
        self.assertEqual(reply.edit_count, 1)
        self.assertEqual(
            Notification.objects.filter(recipient=self.alice, kind=Notification.REPLY).count(), 1
        )

    def test_a_deleted_held_note_leaves_nothing_held(self):
        self.deliver(self.mention(1, "alice", "bob", "carol"))
        self.deliver(self.mention(1, "alice", "bob", "carol"), to="bob")
        self.deliver(self.mention(9, "alice", "bob", "carol"))

        self.deliver(self.deletion(1))

        self.assertEqual([_note_of(rec) for rec in self.held()], ["https://spam.example/notes/9"])

    # --- Forgotten --------------------------------------------------------------

    def test_held_and_rejected_rows_go_once_older_than_the_moderators_keep_them(self):
        self.screen(kept_days=3)
        for n in (1, 2, 3):
            self.deliver(self.mention(n, "alice", "bob", "carol"))
        old, rejected, recent = self.held()
        reject_held(rejected)
        processed = FediInboxActivity.objects.create(
            actor=self.alice.fediactor, body="{}", status=FediInboxActivity.PROCESSED
        )
        FediInboxActivity.objects.filter(pk__in=[old.pk, rejected.pk, processed.pk]).update(
            created_at=timezone.now() - timedelta(days=4)
        )

        self.assertEqual(forget_held_mentions(), 2)

        self.assertEqual(
            set(FediInboxActivity.objects.values_list("pk", flat=True)),
            {recent.pk, processed.pk},
        )


def _note_of(rec):
    return json.loads(rec.body)["object"]["id"]
