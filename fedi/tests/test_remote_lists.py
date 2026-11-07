"""A peer's list is kept off the post that carries it, and only as its author says."""

import json
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import DataError, IntegrityError
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from fedi.audience import AS_PUBLIC, DIRECT_AUDIENCE, FOLLOWERS_AUDIENCE, PUBLIC_AUDIENCE
from fedi.cards import LIST
from fedi.models import (
    FediBoost,
    FediFollowing,
    FediRemoteActivity,
    FediRemoteActor,
    FediRemoteList,
    FediRemoteListItem,
)
from fedi.services import remote_lists, remote_sync
from fedi.services.host_budget import site_of
from fedi.services.pieces import LIST_NAME_MAX, list_name
from fedi.services.prune import orphans, prune
from fedi.services.remote_lists import (
    DESCRIPTION_MAX,
    NOTE_MAX,
    REMOTE_LIST_MAX_ITEMS,
    absorb_list_note,
)
from fedi.services.remote_sync import sync_remote_actor
from fedi.tasks import process_inbox_activity
from fedi.tests.fakes import A_SIGNATURE
from fedi.tests.peer_lists import (
    BOB,
    CAROL,
    EARLY,
    ITEMS_URL,
    LATER,
    LATEST,
    LIST_ID,
    item,
    list_post,
    note_url,
    work,
)
from fedi.views import inbox

AP_CT = 'application/ld+json; profile="https://www.w3.org/ns/activitystreams"'
NEODB = "https://neodb.example/users/dora/"


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class APeersListIsKeptTests(TestCase):
    def setUp(self):
        cache.clear()
        user = get_user_model().objects.create_user(username="alice", password="pwd")
        profile = user.userprofile
        profile.fedi_enabled = True
        profile.save()
        self.actor = user.fediactor
        self.bob = FediRemoteActor.objects.create(
            id=BOB, username="bob", host="remote.example", is_moviebuff=True
        )

    def follow(self, author=BOB):
        FediFollowing.objects.create(
            actor=self.actor,
            remote_actor_id=author,
            state=FediFollowing.ACCEPTED,
            follow_ap_id=f"https://example.com/users/alice/follows/{author}",
        )

    def deliver(self, activity, *, signer=BOB):
        req = RequestFactory().post(
            "/users/alice/inbox",
            json.dumps(activity),
            content_type=AP_CT,
            HTTP_SIGNATURE=A_SIGNATURE,
        )
        with (
            patch("fedi.tasks.verify_http_signature") as verify,
            patch("fedi.views.process_inbox_activity.delay") as queued,
            patch("fedi.tasks._queue"),
        ):
            verify.return_value = ({"id": signer}, f"{signer}#main-key")
            queued.side_effect = lambda rec_id: process_inbox_activity(rec_id)
            return inbox(req, "alice")

    def delete(self, note_id, *, signer=BOB):
        self.deliver(
            {
                "id": f"{note_id}/delete",
                "type": "Delete",
                "actor": signer,
                "object": note_id,
            },
            signer=signer,
        )

    def kept(self, payload):
        """Deliver ``payload`` from a followed Bob, and return the list kept, if any."""
        if not FediFollowing.objects.filter(remote_actor_id=BOB).exists():
            self.follow()
        self.deliver(payload)
        return FediRemoteList.objects.first()

    def titles(self, row=None):
        row = row or FediRemoteList.objects.get()
        return list(row.items.values_list("work_url", flat=True))

    def carol(self):
        return FediRemoteActor.objects.create(
            id=CAROL, username="carol", host="remote.example", is_moviebuff=True
        )

    def test_a_followed_moviebuff_peers_list_is_kept_with_its_items_inline(self):
        row = self.kept(list_post(items=[item(work(1), "Start here"), item(work(2))]))

        self.assertEqual(row.remote_actor_id, BOB)
        self.assertEqual(row.note_id, note_url())
        self.assertEqual(row.list_id, LIST_ID.rstrip("/"))
        self.assertEqual(row.name, "Films for a rainy Sunday")
        self.assertEqual(row.description, "Slow ones.")
        self.assertEqual(row.audience, PUBLIC_AUDIENCE)
        self.assertTrue(row.listed)
        self.assertEqual(row.updated, parse_datetime(EARLY))
        self.assertEqual(row.items_updated, row.updated)
        self.assertEqual(
            list(row.items.values_list("position", "work_url", "note")),
            [(0, work(1), "Start here"), (1, work(2), "")],
        )

    def test_a_neodb_collection_is_kept_and_its_titles_scheduled_for_reading(self):
        FediRemoteActor.objects.create(
            id=NEODB, username="dora", host="neodb.example", is_catalogue=True
        )
        self.follow(NEODB)
        collection = "https://neodb.example/collection/AbC"
        post = {
            "id": "https://neodb.example/@dora/posts/9/",
            "type": "Create",
            "actor": NEODB,
            "to": [AS_PUBLIC],
            "object": {
                "id": "https://neodb.example/@dora/posts/9/",
                "type": "Note",
                "attributedTo": NEODB,
                "content": "<p><b>Noir</b></p>",
                "to": [AS_PUBLIC],
                "relatedWith": [
                    {
                        "id": collection,
                        "type": "Shelf",
                        "name": "Noir",
                        "content": "**Dark** ones",
                        "mediaType": "text/markdown",
                        "published": EARLY,
                        "updated": LATER,
                        "attributedTo": NEODB,
                        "href": collection,
                        "totalItems": 4,
                        "first": f"{collection}/items?page=1",
                        "last": f"{collection}/items?page=1",
                    }
                ],
            },
        }
        before = timezone.now()

        self.deliver(post, signer=NEODB)

        row = FediRemoteList.objects.get()
        self.assertEqual(row.description, "**Dark** ones")
        self.assertEqual(row.total, 4)
        self.assertEqual(row.items_url, f"{collection}/items?page=1")
        self.assertFalse(row.items.exists())
        self.assertGreaterEqual(row.read_after, before + timedelta(seconds=60))
        self.assertLessEqual(row.read_after, timezone.now() + timedelta(seconds=60))

    def test_a_list_from_an_account_nobody_follows_is_not_kept_from_the_inbox(self):
        self.deliver(list_post(items=[item(work(1))]))

        self.assertFalse(FediRemoteList.objects.exists())
        self.assertFalse(FediRemoteActivity.objects.exists())

    def test_a_list_read_off_an_outbox_is_kept(self):
        self.read_off_the_outbox([list_post(items=[item(work(1))])])

        self.assertEqual(self.titles(), [work(1)])

    def read_off_the_outbox(self, entries):
        def walk(_outbox, **_kwargs):
            yield entries, ""

        actor = {"id": BOB, "type": "Person", "preferredUsername": "bob", "outbox": f"{BOB}/outbox"}
        with (
            patch("fedi.services.remote_sync.fetch_actor", return_value=actor),
            patch("fedi.services.remote_sync.is_moviebuff_actor", return_value=True),
            patch("fedi.services.remote_sync.is_catalogue_actor", return_value=False),
            patch("fedi.services.remote_sync.collection_pages", side_effect=walk),
        ):
            return sync_remote_actor(BOB)

    def test_a_post_holding_a_nul_is_kept_neither_as_a_list_nor_as_a_post(self):
        self.read_off_the_outbox(
            [
                list_post(1, items=[item(work(1) + "\x00")]),
                list_post(2, list_id=f"{LIST_ID}-2", items=[item(work(2))]),
            ]
        )

        self.assertEqual(
            list(FediRemoteList.objects.values_list("note_id", flat=True)), [note_url(2)]
        )
        self.assertEqual(
            list(FediRemoteActivity.objects.values_list("object_id", flat=True)), [note_url(2)]
        )

    def test_a_post_holding_a_lone_surrogate_is_kept_neither_as_a_list_nor_as_a_post(self):
        tagged = list_post(1, items=[item(work(1))])
        tagged["object"]["tag"] = [{"type": "Hashtag", "name": "#films\ud800"}]
        summed = list_post(3, list_id=f"{LIST_ID}-3", items=[item(work(3))])
        summed["object"]["summary"] = "Slow \udfff ones"

        self.read_off_the_outbox(
            [tagged, list_post(2, list_id=f"{LIST_ID}-2", items=[item(work(2))]), summed]
        )

        self.assertEqual(
            list(FediRemoteList.objects.values_list("note_id", flat=True)), [note_url(2)]
        )
        self.assertEqual(
            list(FediRemoteActivity.objects.values_list("object_id", flat=True)), [note_url(2)]
        )

    def test_a_delivered_post_holding_a_lone_surrogate_keeps_no_list(self):
        post = list_post(items=[item(work(1))])
        post["object"]["tag"] = [{"type": "Hashtag", "name": "#films\ud800"}]

        self.assertIsNone(self.kept(post))
        self.assertFalse(FediRemoteActivity.objects.exists())

    def test_a_list_whose_post_the_database_refuses_is_not_kept_either(self):
        keep = remote_sync.keep_carrier

        def refused_once(remote_actor, ap_id, payload, kept):
            if payload["object"]["id"].rstrip("/") == note_url(1):
                raise DataError("refused")
            return keep(remote_actor, ap_id, payload, kept)

        with patch("fedi.services.remote_sync.keep_carrier", side_effect=refused_once):
            self.read_off_the_outbox(
                [
                    list_post(1, items=[item(work(1))]),
                    list_post(2, list_id=f"{LIST_ID}-2", items=[item(work(2))]),
                ]
            )

        self.assertEqual(
            list(FediRemoteList.objects.values_list("note_id", flat=True)), [note_url(2)]
        )
        self.assertEqual(
            list(FediRemoteActivity.objects.values_list("object_id", flat=True)), [note_url(2)]
        )

    def test_a_note_the_database_refuses_holds_up_none_after_it_on_the_outbox(self):
        store = remote_sync._store

        def refused_once(remote_actor, ap_id, payload, **kwargs):
            if payload["object"]["id"].rstrip("/") == note_url(1):
                raise DataError("refused")
            return store(remote_actor, ap_id, payload, **kwargs)

        with patch("fedi.services.remote_sync._store", side_effect=refused_once):
            self.read_off_the_outbox(
                [
                    list_post(1, items=[item(work(1))]),
                    list_post(2, list_id=f"{LIST_ID}-2", items=[item(work(2))]),
                ]
            )

        self.assertEqual(
            list(FediRemoteActivity.objects.values_list("object_id", flat=True)), [note_url(2)]
        )

    def test_a_mastodon_accounts_list_shaped_note_stays_a_post(self):
        self.bob.is_moviebuff = False
        self.bob.save()

        self.kept(list_post(items=[item(work(1))]))

        self.assertFalse(FediRemoteList.objects.exists())
        self.assertTrue(FediRemoteActivity.objects.filter(object_id=note_url()).exists())

    def test_the_carrier_note_is_also_kept_as_a_post(self):
        self.kept(list_post(items=[item(work(1))]))

        carrier = FediRemoteActivity.objects.get()
        self.assertEqual(carrier.object_id, note_url())
        self.assertEqual(carrier.action, LIST)

    def refused(self, payload):
        """Assert ``payload`` keeps no list, and that its post is kept all the same."""
        self.assertIsNone(self.kept(payload))
        self.assertTrue(FediRemoteActivity.objects.exists())

    def test_a_note_on_another_host_than_its_author_is_not_kept_at_all(self):
        post = list_post(items=[item(work(1))])
        post["object"]["id"] = "https://elsewhere.example/notes/list-1"

        self.assertIsNone(self.kept(post))
        self.assertFalse(FediRemoteActivity.objects.exists())

    def test_a_note_attributed_to_somebody_else_is_not_kept_at_all(self):
        post = list_post(items=[item(work(1))])
        post["object"]["attributedTo"] = CAROL

        self.assertIsNone(self.kept(post))
        self.assertFalse(FediRemoteActivity.objects.exists())

    def test_an_envelope_on_another_host_is_refused(self):
        self.refused(list_post(list_id="https://elsewhere.example/lists/7/", items=[]))

    def test_an_address_a_browser_reads_on_another_host_is_refused(self):
        tricks = (
            "https://evil.example\\@remote.example/lists/7",
            "https://evil.example@remote.example/lists/7",
            "https://remote.example\t/lists/7",
            "https://remote.example/lists/7 ",
        )
        for index, address in enumerate(tricks, start=1):
            with self.subTest(address=address):
                self.assertIsNone(self.kept(list_post(index=index, list_id=address, items=[])))
                post = list_post(index=index + 10, items=[])
                post["object"]["id"] = address.replace("lists/7", f"notes/{index}")
                self.assertIsNone(self.kept(post))

    def test_a_note_address_carrying_an_at_sign_in_its_path_is_kept(self):
        # Takahē, and so NeoDB, mints posts under /@name@host/posts/.
        post = list_post(items=[])
        post["object"]["id"] = "https://remote.example/@bob@remote.example/posts/1/"

        self.assertIsNotNone(self.kept(post))

    def test_an_envelope_attributed_to_somebody_else_is_refused(self):
        self.refused(list_post(attributedTo={"id": CAROL}, items=[]))

    def test_naive_missing_or_impossible_dates_are_refused(self):
        cases = {
            "naive": {"updated": "2026-10-01T10:00:00"},
            "missing": {"published": None},
            "impossible": {"updated": "2026-02-30T10:00:00+00:00"},
            "not a string": {"published": 20261001},
            "unreadable": {"updated": "yesterday"},
        }
        for index, (case, dates) in enumerate(cases.items(), start=1):
            with self.subTest(case):
                post = list_post(index=index, items=[])
                post["object"]["relatedWith"][0].update(dates)
                post["object"]["relatedWith"][0] = {
                    k: v for k, v in post["object"]["relatedWith"][0].items() if v is not None
                }
                self.assertIsNone(self.kept(post))
        self.assertEqual(FediRemoteActivity.objects.count(), len(cases))

    def test_a_published_alone_stands_for_its_update(self):
        row = self.kept(list_post(updated=None, items=[]))

        self.assertEqual(row.updated, parse_datetime(EARLY))

    def test_a_claimed_future_update_is_held_to_now(self):
        before = timezone.now()

        row = self.kept(list_post(updated="2999-01-01T00:00:00.000000+00:00", items=[]))

        self.assertGreaterEqual(row.updated, before)
        self.assertLessEqual(row.updated, timezone.now())

    def test_an_account_keeps_no_more_lists_than_its_share(self):
        with patch("fedi.services.remote_lists.REMOTE_LISTS_PER_ACTOR", 1):
            first = absorb_list_note(self.bob, list_post(items=[]))
            more = absorb_list_note(self.bob, list_post(index=2, list_id=f"{LIST_ID}2", items=[]))
            again = absorb_list_note(
                self.bob, list_post(verb="Update", updated=LATER, items=[item(work(1))])
            )

        self.assertIsNone(more)
        self.assertEqual(again, first)
        self.assertEqual(FediRemoteList.objects.count(), 1)

    def test_an_account_keeps_no_more_titles_than_its_share(self):
        with patch("fedi.services.remote_lists.REMOTE_LIST_ITEMS_PER_ACTOR", 3):
            absorb_list_note(self.bob, list_post(items=[item(work(1)), item(work(2))]))
            other = absorb_list_note(
                self.bob,
                list_post(index=2, list_id=f"{LIST_ID}2", items=[item(work(3)), item(work(4))]),
            )

        self.assertEqual(self.titles(other), [work(3)])

    def test_a_site_is_the_name_its_hosts_are_registered_under(self):
        for host, site in (
            ("s9.lists.evil.example", "evil.example"),
            ("Mastodon.Social", "mastodon.social"),
            ("a.b.example.co.uk", "example.co.uk"),
            ("films.example.de", "example.de"),
            ("203.0.113.7", "203.0.113.7"),
            ("s1.evil.example.", "evil.example"),
            ("films.bücher.example", "xn--bcher-kva.example"),
            ("Films.XN--Bcher-kva.Example.", "xn--bcher-kva.example"),
        ):
            with self.subTest(host):
                self.assertEqual(site_of(host), site)

    def an_account_on_another_host_of_the_site(self):
        return FediRemoteActor.objects.create(
            id="https://lists.remote.example/users/eve",
            username="eve",
            host="lists.remote.example",
            is_moviebuff=True,
        )

    def test_a_site_keeps_no_more_lists_than_its_share_whatever_its_accounts(self):
        eve = self.an_account_on_another_host_of_the_site()
        with patch("fedi.services.remote_lists.REMOTE_LISTS_PER_SITE", 1):
            absorb_list_note(self.bob, list_post(items=[]))
            more = absorb_list_note(
                eve,
                another_hosts_list(eve, items=[]),
            )

        self.assertIsNone(more)
        self.assertEqual(FediRemoteList.objects.count(), 1)

    def test_a_site_keeps_no_more_titles_than_its_share_whatever_its_accounts(self):
        eve = self.an_account_on_another_host_of_the_site()
        with patch("fedi.services.remote_lists.REMOTE_LIST_ITEMS_PER_SITE", 3):
            absorb_list_note(self.bob, list_post(items=[item(work(1)), item(work(2))]))
            other = absorb_list_note(
                eve,
                another_hosts_list(eve, items=[item(work(3)), item(work(4))]),
            )

        self.assertEqual(self.titles(other), [work(3)])

    def accounts_spelling_one_site_apart(self):
        """Two accounts on one site, its name spelled two ways and neither plainly."""
        return [
            FediRemoteActor.objects.create(
                id=f"https://{host}/users/{name}", username=name, host=host, is_moviebuff=True
            )
            for name, host in (
                ("eve", "lists.bücher.example."),
                ("dan", "films.xn--bcher-kva.example."),
            )
        ]

    def test_a_site_keeps_no_more_lists_than_its_share_however_it_is_spelled(self):
        eve, dan = self.accounts_spelling_one_site_apart()
        with patch("fedi.services.remote_lists.REMOTE_LISTS_PER_SITE", 1):
            kept = absorb_list_note(eve, another_hosts_list(eve, items=[]))
            more = absorb_list_note(dan, another_hosts_list(dan, items=[]))

        self.assertIsInstance(kept, FediRemoteList)
        self.assertIsNone(more)

    def test_a_site_keeps_no_more_titles_than_its_share_however_it_is_spelled(self):
        eve, dan = self.accounts_spelling_one_site_apart()
        with patch("fedi.services.remote_lists.REMOTE_LIST_ITEMS_PER_SITE", 3):
            absorb_list_note(eve, another_hosts_list(eve, items=[item(work(1)), item(work(2))]))
            other = absorb_list_note(
                dan, another_hosts_list(dan, items=[item(work(3)), item(work(4))])
            )

        self.assertEqual(self.titles(other), [work(3)])

    def test_a_date_no_database_could_give_back_is_refused(self):
        for index, moment in enumerate(
            ("9999-12-31T23:59:59-15:00", "0001-01-01T00:00:00+15:00"), start=1
        ):
            with self.subTest(moment):
                post = list_post(index=index, published=moment, updated=None, items=[])
                self.assertIsNone(absorb_list_note(self.bob, post))
        self.assertFalse(FediRemoteList.objects.exists())

    def test_a_claimed_future_publication_is_held_to_now(self):
        post = list_post(published="2999-01-01T00:00:00+00:00", updated=None, items=[])

        row = absorb_list_note(self.bob, post)

        self.assertLessEqual(row.published, timezone.now())

    def test_a_description_too_deeply_nested_to_strip_is_left_out(self):
        content = "<a" + "<" * 60 + "b" * 1000

        row = absorb_list_note(self.bob, list_post(items=[], mediaType=None, content=content))

        self.assertEqual(row.description, "")

    def test_whatever_fails_keeping_a_list_leaves_its_post_an_ordinary_one(self):
        with patch("fedi.services.remote_lists._absorb", side_effect=RuntimeError("broken")):
            self.assertIsNone(absorb_list_note(self.bob, list_post(items=[])))

    def test_an_address_longer_than_its_column_is_refused_and_the_walk_carries_on(self):
        too_long = "https://remote.example/" + "a" * 478
        self.assertEqual(len(too_long), 501)

        self.read_off_the_outbox(
            [
                list_post(index=1, list_id=too_long, items=[]),
                list_post(index=2, list_id="https://remote.example/lists/8/", first=too_long),
                list_post(index=3, list_id="https://remote.example/lists/9/", items=[]),
            ]
        )

        self.assertEqual(FediRemoteActivity.objects.count(), 3)
        self.assertEqual(
            list(FediRemoteList.objects.order_by("note_id").values_list("note_id", "items_url")),
            [(note_url(2), ""), (note_url(3), "")],
        )

    def test_a_total_too_large_or_not_a_number_is_stored_as_zero(self):
        for index, total in enumerate((2**31, "x", True, -1), start=1):
            with self.subTest(total=total):
                self.kept(list_post(index=index, list_id=f"{LIST_ID}{index}", totalItems=total))
                row = FediRemoteList.objects.get(note_id=note_url(index))
                self.assertEqual(row.total, 0)

    def test_an_update_that_does_not_advance_changes_nothing(self):
        self.kept(list_post(items=[item(work(1))]))

        self.deliver(list_post(verb="Update", name="Renamed", items=[item(work(2))]))

        row = FediRemoteList.objects.get()
        self.assertEqual(row.name, "Films for a rainy Sunday")
        self.assertEqual(self.titles(row), [work(1)])

    def test_an_update_that_does_not_advance_still_narrows_the_audience(self):
        self.kept(list_post(items=[]))
        narrowings = [
            ("unlisted", {"to": [f"{BOB}/followers"], "cc": [AS_PUBLIC]}, PUBLIC_AUDIENCE, False),
            ("followers", {"to": [f"{BOB}/followers"], "cc": []}, FOLLOWERS_AUDIENCE, False),
            ("direct", {"to": [self.actor.actor_id, CAROL], "cc": []}, DIRECT_AUDIENCE, False),
            ("fewer named", {"to": [self.actor.actor_id], "cc": []}, DIRECT_AUDIENCE, False),
        ]
        for case, addressing, audience, listed in narrowings:
            with self.subTest(case):
                self.deliver(list_post(verb="Update", items=[], **addressing))
                row = FediRemoteList.objects.get()
                self.assertEqual((row.audience, row.listed), (audience, listed))
        self.assertEqual(row.addressees, f" {self.actor.actor_id} ")

        self.deliver(list_post(verb="Update", items=[], to=[AS_PUBLIC], cc=[]))

        self.assertEqual(FediRemoteList.objects.get().audience, DIRECT_AUDIENCE)

    def test_an_older_update_arriving_after_a_newer_one_changes_nothing(self):
        self.kept(list_post(verb="Update", updated=LATEST, name="Newest", items=[item(work(3))]))

        self.deliver(list_post(verb="Update", updated=LATER, name="Older", items=[item(work(2))]))

        row = FediRemoteList.objects.get()
        self.assertEqual(row.name, "Newest")
        self.assertEqual(self.titles(row), [work(3)])

    def test_a_newer_update_replaces_what_the_list_says(self):
        self.kept(list_post(items=[item(work(1))]))

        self.deliver(list_post(verb="Update", updated=LATER, name="Renamed", items=[item(work(2))]))

        row = FediRemoteList.objects.get()
        self.assertEqual((row.name, row.updated), ("Renamed", parse_datetime(LATER)))
        self.assertEqual(self.titles(row), [work(2)])

    def carriers(self):
        return list(FediRemoteActivity.objects.order_by("pk").values_list("ap_id", flat=True))

    def test_each_newer_update_leaves_its_list_one_post_and_keeps_its_boosts(self):
        self.kept(list_post(items=[item(work(1))]))
        dan = FediRemoteActor.objects.create(
            id="https://other.example/users/dan", username="dan", host="other.example"
        )
        FediBoost.objects.create(
            ap_id="https://other.example/boosts/1",
            booster=dan,
            activity=FediRemoteActivity.objects.get(),
        )

        self.deliver(list_post(verb="Update", updated=LATER, items=[item(work(2))]))
        newest = list_post(verb="Update", updated=LATEST, items=[item(work(3))])
        self.deliver(newest)

        self.assertEqual(self.carriers(), [newest["id"]])
        self.assertEqual(FediBoost.objects.get().activity.ap_id, newest["id"])

    def test_an_older_update_arriving_late_is_not_kept_beside_the_newer_one(self):
        newest = list_post(verb="Update", updated=LATEST, items=[item(work(3))])
        self.kept(newest)

        self.deliver(list_post(verb="Update", updated=LATER, items=[item(work(2))]))

        self.assertEqual(self.carriers(), [newest["id"]])

    def test_a_list_posts_address_here_outlives_its_edits(self):
        self.kept(list_post(items=[item(work(1))]))
        first = FediRemoteActivity.objects.get().pk
        address = reverse("remote_note", args=[first])
        self.assertEqual(self.client.get(address).status_code, 200)

        newest = list_post(verb="Update", updated=LATER, name="Renamed", items=[item(work(2))])
        self.deliver(newest)

        self.assertContains(self.client.get(address), "Renamed")
        self.assertEqual(
            list(FediRemoteActivity.objects.values_list("pk", "ap_id")), [(first, newest["id"])]
        )

    def test_an_edit_a_later_one_overtook_while_it_was_stored_is_not_kept(self):
        self.kept(list_post(items=[item(work(1))]))
        later = list_post(verb="Update", updated=LATER, items=[item(work(2))])
        latest = list_post(verb="Update", updated=LATEST, items=[item(work(3))])
        absorb = remote_sync.absorb_list_note

        def overtaken(remote_actor, payload):
            kept = absorb(remote_actor, payload)
            if payload["id"] == later["id"]:
                # Another worker stores the next edit between this one's read
                # of the list and its keeping of the post.
                remote_sync.record_remote_activity(BOB, latest)
            return kept

        with patch.object(remote_sync, "absorb_list_note", side_effect=overtaken):
            self.deliver(later)

        self.assertEqual(self.carriers(), [latest["id"]])
        self.assertEqual(self.titles(), [work(3)])

    def test_an_edit_stored_as_its_lists_first_post_is_still_kept_as_the_list(self):
        self.kept(list_post(items=[item(work(1))]))
        first = FediRemoteActivity.objects.get().pk
        edit = list_post(verb="Update", updated=LATER, name="Renamed", items=[item(work(2))])
        absorb = remote_lists._absorb
        calls = []

        def raced(remote_actor, said):
            calls.append(said)
            if len(calls) == 1:
                # The Create's worker inserted the list's row first: this one
                # read no row, got as far as saving its own, and was refused.
                said.pop("entries")
                raise IntegrityError("duplicate key value violates unique constraint")
            return absorb(remote_actor, said)

        with patch.object(remote_lists, "_absorb", side_effect=raced):
            self.deliver(edit)

        self.assertEqual(
            list(FediRemoteActivity.objects.values_list("pk", "ap_id")), [(first, edit["id"])]
        )
        self.assertEqual(FediRemoteList.objects.get().name, "Renamed")
        self.assertEqual(self.titles(), [work(2)])

    def test_an_edit_refused_twice_for_its_lists_row_is_not_kept_as_a_plain_post(self):
        self.follow()
        create = list_post(items=[item(work(1))])
        self.deliver(create)
        edit = list_post(verb="Update", updated=LATER, name="Renamed", items=[item(work(2))])

        with (
            patch.object(remote_lists, "_absorb", side_effect=IntegrityError("duplicate key")),
            self.assertRaises(IntegrityError),
        ):
            remote_sync.record_remote_activity(BOB, edit)

        self.assertEqual(self.carriers(), [create["id"]])

    def test_an_update_that_only_narrows_the_list_stands_alone(self):
        self.kept(list_post(items=[]))
        narrowed = list_post(verb="Update", items=[], to=[f"{BOB}/followers"], cc=[])

        self.deliver(narrowed)

        self.assertEqual(self.carriers(), [narrowed["id"]])
        self.assertEqual(FediRemoteActivity.objects.get().audience, FOLLOWERS_AUDIENCE)

    def test_the_same_delivery_twice_leaves_one_list(self):
        self.kept(list_post(items=[item(work(1))]))
        self.deliver(list_post(items=[item(work(1))]))

        self.assertEqual(FediRemoteList.objects.count(), 1)
        self.assertEqual(FediRemoteListItem.objects.count(), 1)

    def re_addressed(self):
        """Return the post that replaces ``list_post()`` once its author narrows it."""
        return list_post(index=2, updated=LATER, items=[], to=[f"{BOB}/followers"], cc=[])

    def test_a_re_addressed_list_replaces_the_old_one_and_its_post_when_the_create_comes_first(
        self,
    ):
        self.kept(list_post(items=[item(work(1))]))

        self.deliver(self.re_addressed())

        row = FediRemoteList.objects.get()
        self.assertEqual((row.note_id, row.audience), (note_url(2), FOLLOWERS_AUDIENCE))
        self.assertEqual(
            list(FediRemoteActivity.objects.values_list("object_id", flat=True)), [note_url(2)]
        )

        self.delete(f"{note_url(1)}/")

        self.assertEqual(FediRemoteList.objects.get().note_id, note_url(2))

    def test_a_re_addressed_list_replaces_the_old_one_when_the_delete_comes_first(self):
        self.kept(list_post(items=[item(work(1))]))

        self.delete(f"{note_url(1)}/")
        self.assertFalse(FediRemoteList.objects.exists())
        self.deliver(self.re_addressed())

        self.assertEqual(FediRemoteList.objects.get().note_id, note_url(2))

    def test_a_late_create_of_the_superseded_post_is_not_kept_at_all(self):
        self.kept(self.re_addressed())
        # As a server that did not keep lists yet stored it: a plain post.
        FediRemoteActivity.objects.create(
            remote_actor=self.bob,
            ap_id="https://remote.example/activities/list-1-before",
            type="Create",
            payload=list_post(items=[]),
        )

        self.deliver(list_post(verb="Update", items=[item(work(1))]))

        self.assertEqual(FediRemoteList.objects.get().note_id, note_url(2))
        self.assertFalse(FediRemoteActivity.objects.filter(object_id=note_url(1)).exists())

    def test_another_account_cannot_overwrite_a_list_by_naming_its_post(self):
        self.kept(list_post(items=[item(work(1))]))
        self.carol()
        self.follow(CAROL)
        forged = list_post(author=CAROL, updated=LATEST, name="Mine now", items=[item(work(9))])
        forged["id"] = "https://remote.example/activities/carol-1"

        self.deliver(forged, signer=CAROL)

        row = FediRemoteList.objects.get()
        self.assertEqual((row.remote_actor_id, row.name), (BOB, "Films for a rainy Sunday"))
        self.assertEqual(self.titles(row), [work(1)])

    def test_another_account_cannot_delete_a_list(self):
        self.kept(list_post(items=[item(work(1))]))
        self.carol()

        self.delete(f"{note_url()}/", signer=CAROL)

        self.assertTrue(FediRemoteList.objects.exists())

    def test_a_delete_forgets_the_list_and_its_items(self):
        self.kept(list_post(items=[item(work(1)), item(work(2))]))

        self.delete(f"{note_url()}/")

        self.assertFalse(FediRemoteList.objects.exists())
        self.assertFalse(FediRemoteListItem.objects.exists())

    def test_a_delete_spelling_its_author_with_a_slash_forgets_the_list(self):
        self.kept(list_post(items=[item(work(1))]))

        self.delete(f"{note_url()}/", signer=f"{BOB}/")

        self.assertFalse(FediRemoteList.objects.exists())

    def test_a_delete_from_an_author_nobody_follows_forgets_the_list(self):
        self.kept(list_post(items=[item(work(1))]))
        FediFollowing.objects.all().delete()

        self.delete(f"{note_url()}/")

        self.assertFalse(FediRemoteList.objects.exists())

    def test_an_update_that_stops_carrying_a_list_forgets_it(self):
        self.kept(list_post(items=[item(work(1))]))
        edited = list_post(verb="Update", updated=LATER)
        del edited["object"]["relatedWith"]

        self.deliver(edited)

        self.assertFalse(FediRemoteList.objects.exists())
        self.assertTrue(FediRemoteActivity.objects.filter(type="Update").exists())

    def test_erasing_the_peer_forgets_their_lists(self):
        self.kept(list_post(items=[item(work(1))]))

        self.deliver({"id": f"{BOB}#delete", "type": "Delete", "actor": BOB, "object": BOB})

        self.assertFalse(FediRemoteList.objects.exists())
        self.assertFalse(FediRemoteListItem.objects.exists())

    def test_a_list_goes_with_its_pruned_post(self):
        self.kept(list_post(items=[item(work(1))]))
        FediFollowing.objects.all().delete()
        FediRemoteActivity.objects.update(created_at=timezone.now() - timedelta(days=200))

        gone = prune(orphans())

        self.assertEqual(gone["lists"], 1)
        self.assertFalse(FediRemoteList.objects.exists())

    def test_a_post_claiming_a_followed_authors_list_does_not_get_it_pruned(self):
        eve = FediRemoteActor.objects.create(
            id="https://eve.example/users/eve", username="eve", host="eve.example"
        )
        FediRemoteActivity.objects.create(
            remote_actor=eve,
            ap_id="https://eve.example/act/1",
            type="Create",
            payload={"type": "Create", "object": {"id": note_url(), "type": "Note"}},
        )
        self.kept(list_post(items=[item(work(1))]))
        FediRemoteActivity.objects.update(created_at=timezone.now() - timedelta(days=200))

        prune(orphans())

        self.assertTrue(FediRemoteList.objects.filter(remote_actor=self.bob).exists())
        self.assertTrue(FediRemoteActivity.objects.filter(remote_actor=self.bob).exists())

    def test_inline_items_past_the_cap_are_cut(self):
        # Read off an outbox page: the inbox turns a body this big away before reading it.
        self.read_off_the_outbox(
            [list_post(items=[item(work(n)) for n in range(REMOTE_LIST_MAX_ITEMS + 5)])]
        )

        self.assertEqual(FediRemoteListItem.objects.count(), REMOTE_LIST_MAX_ITEMS)
        self.assertEqual(
            FediRemoteListItem.objects.order_by("-position").first().work_url,
            work(REMOTE_LIST_MAX_ITEMS - 1),
        )

    def test_duplicates_and_entries_that_are_not_shelf_items_are_dropped(self):
        self.kept(
            list_post(
                items=[
                    item(work(1), "first"),
                    {"type": "Note", "withRegardTo": work(2)},
                    "https://remote.example/movies/3",
                    item("http://remote.example/movies/4"),
                    item("https://remote.example/" + "a" * 478),
                    {"type": "ShelfItem", "withRegardTo": {"id": work(5)}},
                    item(work(1), "again"),
                    item(work(6)),
                ]
            )
        )

        self.assertEqual(
            list(FediRemoteListItem.objects.values_list("position", "work_url", "note")),
            [(0, work(1), "first"), (1, work(6), "")],
        )

    def test_two_spellings_of_one_address_are_one_item(self):
        self.kept(list_post(items=[item(work(1)), item("https://REMOTE.example/movies/1/")]))

        self.assertEqual(self.titles(), [work(1)])

    def test_names_and_descriptions_are_plain_text_and_notes_keep_their_angle_brackets(self):
        self.kept(
            list_post(
                name="Rainy\x01 Sunday" + "!" * LIST_NAME_MAX,
                content="<p>Slow <b>ones</b> &amp; quiet</p><script>x()</script>",
                mediaType=None,
                items=[
                    item(work(1), "Watch the <Director's Cut> only"),
                    item(work(2), "n" * (NOTE_MAX + 10)),
                ],
            )
        )
        row = FediRemoteList.objects.get()
        self.assertEqual(row.name, ("Rainy Sunday" + "!" * LIST_NAME_MAX)[:LIST_NAME_MAX])
        self.assertEqual(row.description, "Slow ones & quietx()")
        self.assertEqual(
            list(row.items.values_list("note", flat=True)),
            ["Watch the <Director's Cut> only", "n" * NOTE_MAX],
        )

        self.deliver(
            list_post(verb="Update", updated=LATER, content="d" * (DESCRIPTION_MAX + 1), items=[])
        )

        self.assertEqual(FediRemoteList.objects.get().description, "d" * DESCRIPTION_MAX)

    def test_a_name_that_would_draw_as_nothing_is_no_name(self):
        for name, kept in (
            ("\u200b", ""),
            ("\x80\x81", ""),
            ("\ufeff\u2060", ""),
            ("\u2800", ""),
            ("\u3164 \u00a0", ""),
            ("\u034f", ""),
            ("\ufe0f", ""),
            ("\u17b4", ""),
            ("\u180b", ""),
            ("\U000e0100", ""),
            ("\U000e0041\U0001d173", ""),
            ("\u2065", ""),
            ("\ufff0", ""),
            ("\ufe0f\u034f", ""),
            ("A\ufe0f", "A\ufe0f"),
            ("\u2764\ufe0f", "\u2764\ufe0f"),
            ("\u202eevil", "evil"),
            ("Rainy\u2066 Sunday\u2069", "Rainy Sunday"),
            ("\U0001f469\u200d\U0001f373 night", "\U0001f469\u200d\U0001f373 night"),
        ):
            with self.subTest(name=name):
                self.assertEqual(list_name({"name": name}), kept)

    def test_a_warning_over_a_list_post_is_kept_with_the_list_until_an_edit_lifts_it(self):
        warned = list_post(items=[])
        warned["object"]["summary"] = "<b>Violence</b> &amp; worse"

        self.assertEqual(self.kept(warned).warning, "Violence & worse")

        self.deliver(list_post(verb="Update", updated=LATER, items=[]))

        self.assertEqual(FediRemoteList.objects.get().warning, "")

    def test_the_link_to_the_original_is_the_envelope_id_never_its_href(self):
        row = self.kept(list_post(href="javascript:alert(1)", items=[]))

        self.assertEqual(row.href, LIST_ID)

    def test_an_empty_ordered_items_empties_the_list(self):
        self.kept(list_post(items=[item(work(1))]))

        self.deliver(list_post(verb="Update", updated=LATER, items=[]))

        self.assertEqual(self.titles(), [])

    def test_an_envelope_saying_nothing_of_its_items_leaves_them(self):
        self.kept(list_post(items=[item(work(1))]))

        self.deliver(list_post(verb="Update", updated=LATER, name="Renamed"))

        row = FediRemoteList.objects.get()
        self.assertEqual((row.name, self.titles(row)), ("Renamed", [work(1)]))

    def test_an_envelope_naming_its_pages_owes_a_walk(self):
        row = self.kept(list_post(first=ITEMS_URL))

        self.assertEqual(row.items_url, ITEMS_URL)
        self.assertIsNone(row.items_updated)
        self.assertIsNotNone(row.read_after)


def another_hosts_list(author, items):
    """Return a post of ``author``'s carrying a list, all of it on their own host."""
    post = list_post(author=author.id, list_id=f"{author.id}/lists/1", items=items)
    post["object"]["id"] = f"{author.id}/notes/1/"
    return post
