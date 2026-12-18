"""A list's post, drawn as the list wherever a post of ours is drawn."""

import json
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import quote
from uuid import uuid4

from django.contrib.messages import get_messages
from django.db import connection
from django.test import RequestFactory, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from fedi.cards import build_card
from fedi.list_cards import PREVIEW_POSTERS, list_previews
from fedi.models import FediActivity, FediFollowing, FediLike, FediReply, FediReport, FediShare
from fedi.services.list_notes import ListedWork, ListHeader, write_list_note
from fedi.utils import absolute_url
from fedi.views import _answered_card, note_likes, note_shares
from lists.services import QUIET, entry_add, list_create, list_publish
from movies.models import Movie
from notifications.tests.harness import PUBLIC, a_member, a_peer, a_post, deliver
from tv.models import TvShow

PEER = "https://peer.example/users/carol"
PEER_SERVER = "https://peer.example/actor"
AS2_ACCEPT = "application/activity+json"


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class AListCardTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.alice = a_member("alice")
        cls.bob = a_member("bob")
        FediFollowing.objects.create(
            actor=cls.bob.fediactor,
            remote_actor_id=cls.alice.fediactor.actor_id,
            state=FediFollowing.ACCEPTED,
        )
        cls.made = timezone.now() - timedelta(days=3)
        cls.dune = Movie.objects.create(tmdb_id=438631, title="Dune")

    def holding(self):
        """A list's one title: a list holding none is about none, and stays out of feeds."""
        return [self.listed(self.dune)]

    def header(self, number=1, *, title="Films for a rainy day", visibility="public", changed=None):
        url = absolute_url(reverse("list_detail", args=[number]))
        return ListHeader(
            url=url,
            items_url=f"{url}items",
            title=title,
            description="Short ones.",
            visibility=visibility,
            created_at=self.made,
            updated_at=changed or self.made,
        )

    def publish(self, header, works=(), *, activity=None, note_uuid=None, announce=True):
        return write_list_note(
            owner=self.alice,
            header=header,
            works=list(works),
            activity=activity,
            note_uuid=note_uuid,
            announce=announce,
        )

    def films(self, count, *, start=0):
        return [
            Movie.objects.create(
                tmdb_id=1000 + n,
                title=f"Film {n}",
                overview="",
                tmdb_poster_path=f"/film{n}.jpg",
            )
            for n in range(start, start + count)
        ]

    @staticmethod
    def listed(work):
        return ListedWork(url=absolute_url(work.get_absolute_url()), note="")

    @staticmethod
    def note_of(act):
        return act.payload["object"]

    def page(self, url, user=None):
        if user is not None:
            self.client.force_login(user)
        else:
            self.client.logout()
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def home_of(self, user):
        return self.page(reverse("subscribed_timeline"), user)

    def profile_of_alice(self, user=None):
        return self.page(reverse("actor", args=["alice"]), user)

    @staticmethod
    def card_key(note_id):
        return f'data-item-key="{note_id}"'

    def test_a_followers_home_feed_shows_the_list_card_once(self):
        act, note_uuid = self.publish(self.header(), self.holding())
        for n in (1, 2):
            changed = self.made + timedelta(hours=n)
            act, note_uuid = self.publish(
                self.header(changed=changed), self.holding(), activity=act, note_uuid=note_uuid
            )
        note_id = self.note_of(act)["id"]

        body = self.home_of(self.bob)

        self.assertEqual(body.count(self.card_key(note_id)), 1)
        self.assertIn("created a list", body)
        self.assertIn("Films for a rainy day", body)

    def test_an_update_does_not_bring_the_card_back_up(self):
        act, note_uuid = self.publish(self.header(), self.holding())
        later = a_post(self.alice, content="A viewing.")
        FediActivity.objects.filter(payload__object__id=later).update(
            created_at=self.made + timedelta(days=1)
        )

        act, _ = self.publish(
            self.header(title="Films for a wet day", changed=timezone.now()),
            self.holding(),
            activity=act,
            note_uuid=note_uuid,
        )
        body = self.home_of(self.bob)

        self.assertIn("Films for a wet day", body)
        self.assertLess(
            body.index(self.card_key(later)), body.index(self.card_key(self.note_of(act)["id"]))
        )

    def test_a_change_of_audience_does_not_bring_the_card_back_up(self):
        first, note_uuid = self.publish(self.header(), self.holding())
        first_note = self.note_of(first)["id"]
        later = a_post(self.alice, content="A viewing.")
        FediActivity.objects.filter(payload__object__id=later).update(
            created_at=self.made + timedelta(days=1)
        )

        moved, _ = self.publish(
            self.header(visibility="followers"), self.holding(), activity=first, note_uuid=note_uuid
        )
        moved_note = self.note_of(moved)["id"]
        body = self.home_of(self.bob)

        self.assertNotEqual(moved_note, first_note)
        self.assertNotIn(self.card_key(first_note), body)
        self.assertEqual(body.count(self.card_key(moved_note)), 1)
        self.assertLess(body.index(self.card_key(later)), body.index(self.card_key(moved_note)))

    def test_the_owners_activity_tab_shows_the_card_records_included(self):
        act, _ = self.publish(self.header(), announce=False)
        note_id = self.note_of(act)["id"]

        self.assertTrue(act.backfilled)
        self.assertIn(self.card_key(note_id), self.profile_of_alice(self.alice))
        self.assertIn("created a list", self.profile_of_alice(self.alice))
        self.assertNotIn(self.card_key(note_id), self.home_of(self.bob))

    def test_a_card_shows_the_name_the_count_six_posters_and_the_link(self):
        films = self.films(7)
        show = TvShow.objects.create(tmdb_id=1396, title="Breaking Bad", tmdb_poster_path="/bb.jpg")
        works = [films[0], show, *films[1:]]
        lst = self.a_published_list(title="Films for a rainy day", works=works)
        obj = self.note_of(lst.activity)
        self.assertNotIn("orderedItems", obj["relatedWith"][0])

        card = build_card(
            obj, list_preview=list_previews([("", obj)], reaches_out=False).get(("", obj["id"]))
        )

        self.assertEqual(card["kind"], "list")
        self.assertEqual(card["title"], "Films for a rainy day")
        self.assertEqual(card["count"], 8)
        self.assertEqual(card["href"], reverse("list_detail", args=[lst.pk]))
        self.assertEqual(
            [poster["title"] for poster in card["posters"]],
            [work.display_title for work in works[:PREVIEW_POSTERS]],
        )
        self.assertEqual(card["poster"], films[0].poster_url_card)
        body = self.home_of(self.bob)
        self.assertIn("8 titles", body)
        # The name and every poster open the list.
        self.assertEqual(
            body.count(f'href="{reverse("list_detail", args=[lst.pk])}"'), 1 + PREVIEW_POSTERS
        )
        for work in works[:PREVIEW_POSTERS]:
            self.assertIn(f'alt="{work.title}"', body)
            self.assertNotIn(f'href="{work.get_absolute_url()}"', body)
        for work in works[PREVIEW_POSTERS:]:
            self.assertNotIn(f'alt="{work.title}"', body)

    def test_posters_come_from_the_list_never_from_the_titles_its_post_carries(self):
        films = self.films(3)
        act, _ = self.publish(
            self.header(visibility="followers"), [self.listed(film) for film in films]
        )
        obj = self.note_of(act)
        self.assertEqual(len(obj["relatedWith"][0]["orderedItems"]), 3)

        card = build_card(
            obj, list_preview=list_previews([("", obj)], reaches_out=False).get(("", obj["id"]))
        )

        self.assertEqual(card["count"], 3)
        self.assertEqual(card["posters"], ())
        self.assertEqual(card["poster"], "")
        self.assertNotIn("activity-list-posters", self.home_of(self.bob))

    def test_a_peers_list_this_server_does_not_hold_is_drawn_as_its_text(self):
        (film,) = self.films(1)
        obj = {
            "id": "https://peer.example/notes/1",
            "type": "Note",
            "content": f'<p>Desert films</p><p><a href="{film.get_absolute_url()}">Dune</a></p>',
            "relatedWith": [
                {"id": "https://peer.example/collection/1", "type": "Shelf", "name": "Desert"}
            ],
        }

        peer = "https://peer.example/users/pat"
        preview = list_previews([(peer, obj)], reaches_out=True).get((peer, obj["id"]))

        card = build_card(obj, movie=film, list_preview=preview)

        self.assertEqual((card["kind"], card["title"], card["poster"]), ("", "", ""))
        self.assertIn("Desert films", card["content_html"])

    def test_an_answer_to_our_lists_post_hangs_from_the_list(self):
        act, _ = self.publish(self.header())

        card = _answered_card({"inReplyTo": self.note_of(act)["id"]}, None)

        self.assertEqual((card["kind"], card["title"]), ("list", "Films for a rainy day"))

    def test_the_owners_list_card_offers_no_delete_and_no_report(self):
        act, _ = self.publish(self.header(), self.holding())
        list_note = self.note_of(act)["id"]
        entry = a_post(self.alice, content="A viewing.")

        def reporting(note_id):
            return f"{reverse('report_account')}?post={quote(note_id, safe='')}"

        own = self.profile_of_alice(self.alice)
        deleting = f'action="{reverse("delete_activity", args=["alice"])}"'
        self.assertEqual(own.count(deleting), 1)
        self.assertLess(own.index(self.card_key(entry)), own.index(deleting))
        self.assertLess(own.index(deleting), own.index(self.card_key(list_note)))
        self.assertNotIn(reporting(list_note), own)
        self.assertIn(reporting(list_note), self.home_of(self.bob))

    def test_the_owner_is_offered_no_report_on_their_list_card_in_a_feed(self):
        act, _ = self.publish(self.header(), self.holding())
        list_note = self.note_of(act)["id"]
        profile = self.alice.userprofile
        profile.feed_shows_own_posts = True
        profile.save(update_fields=["feed_shows_own_posts"])
        reporting = f"{reverse('report_account')}?post={quote(list_note, safe='')}"

        for feed in ("subscribed_timeline", "local_timeline"):
            with self.subTest(feed):
                body = self.page(reverse(feed), self.alice)
                self.assertIn(self.card_key(list_note), body)
                self.assertNotIn(reporting, body)
                self.assertIn(reporting, self.page(reverse(feed), self.bob))

    def test_the_owners_menu_on_the_lists_post_page_leads_to_the_list(self):
        _act, note_uuid = self.publish(self.header())
        leading = (
            f'<a class="dropdown-item" href="{reverse("list_detail", args=[1])}">'
            '<i class="bi bi-list-ul" aria-hidden="true"></i> Open the list</a>'
        )

        own = self.page(reverse("note_object", args=[note_uuid]), self.alice)
        theirs = self.page(reverse("note_object", args=[note_uuid]), self.bob)

        self.assertInHTML(leading, own)
        self.assertNotIn("Open the list", theirs)

    def test_delete_activity_refuses_a_lists_post(self):
        act, _ = self.publish(self.header())
        note_id = self.note_of(act)["id"]
        self.client.force_login(self.alice)

        response = self.client.post(
            reverse("delete_activity", args=["alice"]), {"note_id": note_id}
        )

        self.assertEqual(response.status_code, 302)
        act.refresh_from_db()
        self.assertIsNone(act.deleted_at)
        self.assertEqual(act.type, "Create")
        self.assertFalse(FediActivity.objects.filter(type="Delete").exists())
        self.assertEqual(
            [str(m) for m in get_messages(response.wsgi_request)],
            ["This post is a list's: delete the list to take it down."],
        )

    def test_the_local_feed_shows_a_public_list_and_not_an_unlisted_one(self):
        public, _ = self.publish(self.header(1, title="Out in the open"))
        unlisted, _ = self.publish(self.header(2, title="Kept quiet", visibility="unlisted"))

        body = self.page(reverse("local_timeline"))

        self.assertIn(self.card_key(self.note_of(public)["id"]), body)
        self.assertIn("Out in the open", body)
        self.assertNotIn(self.card_key(self.note_of(unlisted)["id"]), body)

    def test_a_private_lists_card_is_its_owners_alone(self):
        act, note_uuid = self.publish(self.header(visibility="direct"))
        note_id = self.note_of(act)["id"]
        note_page = reverse("note_object", args=[note_uuid])

        self.assertIn(self.card_key(note_id), self.profile_of_alice(self.alice))
        self.assertIn("Films for a rainy day", self.page(note_page, self.alice))
        self.assertNotIn(self.card_key(note_id), self.profile_of_alice(self.bob))
        self.assertNotIn(self.card_key(note_id), self.profile_of_alice())
        self.assertNotIn(self.card_key(note_id), self.home_of(self.bob))
        self.client.force_login(self.bob)
        self.assertEqual(self.client.get(note_page).status_code, 404)

    def feed_queries(self):
        self.client.force_login(self.bob)
        with CaptureQueriesContext(connection) as queries:
            self.assertEqual(self.client.get(reverse("subscribed_timeline")).status_code, 200)
        return len(queries)

    def test_a_feed_page_without_lists_costs_no_more_queries(self):
        for n in range(3):
            a_post(self.alice, content=f"Viewing {n}.")
        notes = [self.note_of(act) for act in FediActivity.objects.all()]
        self.feed_queries()
        with patch("fedi.views.list_previews", return_value={}):
            without = self.feed_queries()

        with self.assertNumQueries(0):
            self.assertEqual(list_previews((("", note) for note in notes), reaches_out=False), {})
        self.assertEqual(self.feed_queries(), without)

    def test_a_feed_page_of_our_list_cards_costs_a_fixed_number_of_queries(self):
        show = TvShow.objects.create(tmdb_id=1396, title="Breaking Bad")
        self.a_published_list(works=[*self.films(3), show])
        self.feed_queries()
        few = self.feed_queries()

        for number in range(2, 6):
            series = TvShow.objects.create(tmdb_id=2000 + number, title=f"Series {number}")
            self.a_published_list(works=[*self.films(4, start=10 * number), series])
        many = self.feed_queries()

        self.assertEqual(many, few)

    def test_the_note_page_draws_the_list_card_and_its_thread(self):
        act, note_uuid = self.publish(self.header())
        note_id = self.note_of(act)["id"]
        FediReply.objects.create(
            parent_note_id=note_id,
            ap_id=f"{PEER}/replies/1",
            author_actor_id=PEER,
            author_username="carol",
            content_html="<p>Adding one of mine</p>",
            raw={"to": [PUBLIC]},
            published=timezone.now(),
        )

        body = self.page(reverse("note_object", args=[note_uuid]), self.bob)

        self.assertIn("created a list", body)
        self.assertIn("Films for a rainy day", body)
        self.assertIn("Adding one of mine", body)

    def a_published_list(self, visibility="public", *, title="Ghibli", works=()):
        lst = list_create(owner=self.alice, title=title, visibility=visibility)
        for work in works:
            entry_add(lst=lst, work=work, by=self.alice)
        lst.refresh_from_db()
        list_publish(list_id=lst.pk, now=lst.updated_at + QUIET)
        lst.refresh_from_db()
        return lst

    def test_a_peers_like_and_boost_of_a_list_post_are_kept_and_served(self):
        act, note_uuid = self.publish(self.header())
        note_id = self.note_of(act)["id"]
        carol = a_peer(PEER, username="carol", name="Carol")
        for kind, number in (("Like", 1), ("Announce", 2)):
            deliver(
                {
                    "id": f"{PEER}/activities/{number}",
                    "type": kind,
                    "actor": PEER,
                    "to": [PUBLIC],
                    "object": note_id,
                },
                to="alice",
                signed_by=carol,
            )

        self.assertEqual(FediLike.objects.get().parent_note_id, note_id)
        self.assertEqual(FediShare.objects.get().parent_note_id, note_id)
        request = RequestFactory().get("/", HTTP_ACCEPT=AS2_ACCEPT)
        self.assertEqual(json.loads(note_likes(request, note_uuid).content)["totalItems"], 1)
        self.assertEqual(json.loads(note_shares(request, note_uuid).content)["totalItems"], 1)
        line = self.alice.notifications.order_by("pk").first()
        self.assertEqual(line.subject_text, "Films for a rainy day")

    def test_a_flag_naming_a_lists_post_reaches_the_report_queue(self):
        act, _ = self.publish(self.header())
        note_id = self.note_of(act)["id"]
        server = {**a_peer(PEER_SERVER), "type": "Application"}

        deliver(
            {
                "id": f"https://peer.example/flags/{uuid4()}",
                "type": "Flag",
                "actor": PEER_SERVER,
                "content": "Spam",
                "object": [note_id],
            },
            to="alice",
            signed_by=server,
        )

        report = FediReport.objects.get()
        self.assertEqual(report.account, self.alice.fediactor.actor_id)
        self.assertEqual(report.posts, [note_id])

    def test_the_outbox_serves_a_list_post_as_an_unedited_create_after_updates(self):
        act, note_uuid = self.publish(self.header())
        for n in (1, 2):
            act, note_uuid = self.publish(
                self.header(changed=self.made + timedelta(hours=n)),
                activity=act,
                note_uuid=note_uuid,
            )
        self.assertEqual(act.type, "Update")
        note_id = self.note_of(act)["id"]

        response = self.client.get(
            reverse("outbox", args=["alice"]) + "?page=1", HTTP_ACCEPT=AS2_ACCEPT
        )

        (item,) = [
            item for item in response.json()["orderedItems"] if item["object"]["id"] == note_id
        ]
        self.assertEqual(item["type"], "Create")
        self.assertNotIn("updated", item)
        self.assertNotIn("updated", item["object"])
        self.assertEqual(item["object"]["relatedWith"][0]["name"], "Films for a rainy day")
