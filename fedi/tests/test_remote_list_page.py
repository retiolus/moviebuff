"""A peer's lists on their page here, and one of them read like a shelf."""

import re
from datetime import date, timedelta
from unittest.mock import patch
from urllib.parse import quote

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from fedi.answers import note_title
from fedi.audience import AS_PUBLIC
from fedi.list_cards import carrier_post, may_read_list
from fedi.models import (
    FediBlock,
    FediBlocking,
    FediFollowing,
    FediRemoteActivity,
    FediRemoteActor,
    FediRemoteList,
    FediRemoteListItem,
    FediRemoteState,
    ListItemUnmatched,
)
from fedi.services.domains import SUSPEND, block_domain
from fedi.services.remote_lists import (
    REMOTE_LIST_READ_TRIES,
    absorb_list_note,
    replace_items,
)
from fedi.services.topic import settle_list_topic
from fedi.tests.peer_lists import BOB, CAROL, ITEMS_URL, item, list_post, work
from movies.models import Movie, Watched
from notifications.tests.harness import a_member
from tv.models import TvShow
from users.models import UserProfile

FOLLOWERS = f"{BOB}/followers"


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class APeersListPageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.alice = a_member("alice")
        cls.dave = a_member("dave")
        cls.bob = FediRemoteActor.objects.create(
            id=BOB,
            username="bob",
            host="remote.example",
            is_moviebuff=True,
            last_synced_at=timezone.now(),
            outbox_complete=True,
        )
        FediFollowing.objects.create(
            actor=cls.alice.fediactor,
            remote_actor_id=BOB,
            state=FediFollowing.ACCEPTED,
            follow_ap_id="https://example.com/users/alice/follows/bob",
        )
        cls.made = 0

    def kept(self, index=1, *, titles=0, **post):
        """Hold Bob's ``index``-th list, as its post and the list it carries."""
        post.setdefault("list_id", f"https://remote.example/lists/{index}/")
        if "items" not in post and "first" not in post:
            post["items"] = [item(work(1000 * index + n)) for n in range(titles)]
        payload = list_post(index, **post)
        row = absorb_list_note(self.bob, payload)
        FediRemoteActivity.objects.create(
            remote_actor=self.bob, ap_id=payload["id"], type=payload["type"], payload=payload
        )
        return row

    def film(self, title="Film", *, year=2000, genres=None):
        self.made += 1
        return Movie.objects.create(
            tmdb_id=5000 + self.made,
            title=title,
            release_date=date(year, 1, 1),
            genres=genres or [],
            tmdb_poster_path=f"/{self.made}.jpg",
        )

    def series(self, title="Series"):
        self.made += 1
        return TvShow.objects.create(
            tmdb_id=5000 + self.made, title=title, tmdb_poster_path=f"/s{self.made}.jpg"
        )

    def file(self, row, *works):
        """File the items of ``row``, in order, under ``works``; a string marks it unmatched.

        As a read of its titles does, its post is then told whether it holds a title.
        """
        for position, named in enumerate(works):
            fields = {"unmatched": named} if isinstance(named, str) else {}
            if isinstance(named, Movie):
                fields = {"movie": named}
            elif isinstance(named, TvShow):
                fields = {"show": named}
            if named is None:
                continue
            FediRemoteListItem.objects.filter(list=row, position=position).update(**fields)
        settle_list_topic(row)

    def include_other_topics(self):
        UserProfile.objects.filter(user=self.alice).update(feed_shows_other_topics=True)

    def as_reader(self, user):
        if user is None:
            self.client.logout()
        else:
            self.client.force_login(user)

    def tab(self, user=None, query=""):
        self.as_reader(user)
        return self.client.get(
            reverse("remote_profile", args=["remote.example", "bob"]) + f"?tab=lists{query}"
        )

    def page(self, row, user=None, query=""):
        self.as_reader(user)
        return self.client.get(row.get_absolute_url() + query)

    def titles(self, response):
        return [card["title"] for card in response.context["page_obj"]]

    def queries(self, fetch):
        fetch()
        with CaptureQueriesContext(connection) as captured:
            self.assertEqual(fetch().status_code, 200)
        return len(captured)

    def setUp(self):
        # Only a member's request may reach out (moviebuff.throttle.may_reach_out).
        self.client.force_login(get_user_model().objects.create_user(username="signed_in_reader"))

    def test_a_peers_lists_tab_shows_the_lists_the_reader_may_read(self):
        out_in_the_open = self.kept(1, titles=1, name="Out in the open")
        dune = self.film("Dune")
        self.file(out_in_the_open, dune)
        self.kept(2, name="For my followers", to=[FOLLOWERS], cc=[])

        anybody = self.tab().content.decode()
        follower = self.tab(self.alice).content.decode()

        self.assertIn("Out in the open", anybody)
        # Its name and its poster open the list, not the title.
        self.assertEqual(anybody.count(f'href="{out_in_the_open.get_absolute_url()}"'), 2)
        self.assertNotIn(f'href="{dune.get_absolute_url()}"', anybody)
        self.assertNotIn("For my followers", anybody)
        self.assertIn("Out in the open", follower)
        self.assertIn("For my followers", follower)
        self.assertIn('href="?tab=lists"', follower)

    def test_the_tab_counts_the_lists(self):
        self.kept(1)
        self.kept(2, to=[FOLLOWERS], cc=[])

        self.assertEqual(self.tab().context["counts"]["lists"], 1)
        self.assertEqual(self.tab(self.alice).context["counts"]["lists"], 2)
        self.as_reader(self.alice)
        profile = self.client.get(reverse("remote_profile", args=["remote.example", "bob"]))
        self.assertEqual(profile.context["counts"]["lists"], 2)
        self.assertContains(profile, 'href="?tab=lists"')

    def test_the_tab_costs_the_same_for_three_lists_and_thirty(self):
        films = [self.film(f"Film {n}") for n in range(6)]

        def lists(start, stop):
            for index in range(start, stop):
                self.file(self.kept(index, titles=6), *films)

        lists(1, 4)
        few = self.queries(lambda: self.tab(self.alice))
        lists(4, 31)
        many = self.queries(lambda: self.tab(self.alice))

        self.assertEqual(many, few)

    def test_counting_the_lists_reads_none_of_their_titles(self):
        films = [self.film(f"Film {n}") for n in range(3)]
        self.file(self.kept(1, titles=3), *films)
        self.as_reader(self.alice)

        with CaptureQueriesContext(connection) as captured:
            profile = self.client.get(reverse("remote_profile", args=["remote.example", "bob"]))

        self.assertEqual(profile.context["counts"]["lists"], 1)
        counted = [
            query["sql"]
            for query in captured
            if query["sql"].startswith("SELECT COUNT(*)")
            and '"fedi_fediremotelist"."remote_actor_id" =' in query["sql"]
        ]
        self.assertEqual(len(counted), 1)
        self.assertNotIn("fedi_fediremotelistitem", counted[0])

    def test_a_followers_list_shows_only_to_followers(self):
        row = self.kept(to=[FOLLOWERS], cc=[])

        self.assertEqual(self.page(row).status_code, 404)
        self.assertEqual(self.page(row, self.dave).status_code, 404)
        self.assertEqual(self.page(row, self.alice).status_code, 200)

    def test_a_direct_list_shows_only_to_the_members_it_names(self):
        row = self.kept(to=[self.dave.fediactor.actor_id], cc=[])

        self.assertEqual(self.page(row, self.dave).status_code, 200)
        self.assertEqual(self.page(row, self.alice).status_code, 404)
        self.assertEqual(self.page(row).status_code, 404)
        self.assertNotContains(self.tab(self.alice), row.get_absolute_url())

    def test_nothing_shows_across_a_block_either_way(self):
        row = self.kept(name="Films for a rainy Sunday")

        blocking = FediBlocking.objects.create(actor=self.alice.fediactor, remote_actor_id=BOB)
        self.assertEqual(self.page(row, self.alice).status_code, 404)
        self.assertNotIn("lists", self.tab(self.alice).context["counts"])
        blocking.delete()

        FediBlock.objects.create(actor=self.alice.fediactor, remote_actor_id=BOB)
        self.assertEqual(self.page(row, self.alice).status_code, 404)
        self.assertNotContains(self.tab(self.alice), "Films for a rainy Sunday")

    def test_a_suspended_servers_list_is_404(self):
        row = self.kept()
        address = row.get_absolute_url()

        with self.captureOnCommitCallbacks(execute=True):
            block_domain(domain="remote.example", severity=SUSPEND)

        self.assertEqual(self.client.get(address).status_code, 404)
        self.as_reader(self.alice)
        self.assertEqual(self.client.get(address).status_code, 404)

    def test_a_list_kept_from_its_reader_is_404(self):
        row = self.kept(to=[FOLLOWERS], cc=[])
        elsewhere = reverse("remote_list", args=["other.example", "someone", row.pk])

        self.as_reader(self.dave)
        self.assertEqual(self.client.get(elsewhere).status_code, 404)
        self.assertEqual(
            self.client.get(reverse("remote_list", args=["remote.example", "bob", 0])).status_code,
            404,
        )

    def test_a_wrong_handle_in_the_address_is_redirected(self):
        row = self.kept()

        moved = self.client.get(reverse("remote_list", args=["other.example", "someone", row.pk]))
        spelled = self.client.get(reverse("remote_list", args=["REMOTE.example", "Bob", row.pk]))

        self.assertRedirects(moved, row.get_absolute_url(), fetch_redirect_response=False)
        self.assertEqual(moved.status_code, 302)
        self.assertEqual(spelled.status_code, 200)

    def test_the_list_reads_like_a_shelf_with_its_sorts_and_filters(self):
        row = self.kept(titles=3)
        self.file(
            row,
            self.film("Belle", year=2021, genres=["Animation"]),
            self.film("Akira", year=1988, genres=["Animation"]),
            self.film("Casablanca", year=1942, genres=["Drama"]),
        )

        opened = self.page(row)
        self.assertEqual(self.titles(opened), ["Belle", "Akira", "Casablanca"])
        self.assertEqual(opened.context["shelf"]["sort"], "position")
        self.assertNotIn("recent", [option["key"] for option in opened.context["shelf"]["options"]])
        self.assertContains(opened, 'class="shelf-controls"')
        self.assertEqual(
            self.titles(self.page(row, query="?sort=title")), ["Akira", "Belle", "Casablanca"]
        )
        self.assertEqual(self.titles(self.page(row, query="?genre=Animation")), ["Belle", "Akira"])
        self.assertEqual(self.titles(self.page(row, query="?decade=1940")), ["Casablanca"])
        narrowed = self.page(row, query="?decade=1940&genre=Animation")
        self.assertEqual(narrowed.context["shelf"]["genre"], "Animation")
        self.assertEqual(self.titles(narrowed), [])
        self.assertContains(narrowed, "Nothing on this list matches.")

    def test_ranks_count_only_the_titles_shown(self):
        row = self.kept(titles=4)
        first, second = self.film("First"), self.film("Second")
        self.file(row, first, ListItemUnmatched.OTHER, None, second)

        cards = list(self.page(row).context["page_obj"])

        self.assertEqual(
            [(card["title"], card["rank"]) for card in cards], [("First", 1), ("Second", 2)]
        )

    def test_a_work_twice_on_a_peers_list_is_drawn_once(self):
        row = self.kept(titles=3)
        dune, alien = self.film("Dune"), self.film("Alien")
        self.file(row, dune, alien, dune)

        response = self.page(row)

        self.assertEqual(self.titles(response), ["Dune", "Alien"])
        self.assertEqual(response.context["shelf"]["holds"], 2)
        self.assertEqual(self.tab().context["page_obj"][0].shown, 2)

    def test_the_page_says_what_was_left_out_and_what_could_not_be_read(self):
        row = self.kept(titles=4)
        other, unreadable = ListItemUnmatched.OTHER, ListItemUnmatched.UNREADABLE
        self.file(row, self.film("Dune"), other, other, unreadable)

        body = self.page(row).content.decode()

        self.assertIn(
            "2 other items on this list are not movies or whole series and stay on remote.example.",
            body,
        )
        self.assertIn("1 title could not be read from remote.example.", body)
        self.assertNotIn("Still loading", body)

    def test_a_list_still_being_read_says_so(self):
        pending = self.kept(1, titles=2)
        self.file(pending, self.film("Dune"))
        walked = self.kept(2, first=ITEMS_URL, totalItems=40)
        done = self.kept(3, titles=1)
        self.file(done, self.film("Alien"))

        reading = "Still loading this list. Reload in a moment."
        self.assertContains(self.page(pending), reading)
        self.assertContains(self.page(walked), reading)
        self.assertNotContains(self.page(done), reading)
        self.assertNotContains(self.page(walked), "were loaded")

    def walked(self, *works, total, tries=0, capped=False):
        """Hold a list read off its pages: ``works`` read, ``total`` on its server."""
        row = self.kept(first=ITEMS_URL, totalItems=total)
        replace_items(row, [item(work(n)) for n in range(len(works))])
        self.file(row, *works)
        FediRemoteList.objects.filter(pk=row.pk).update(
            items_updated=None if tries else row.updated, items_tries=tries, items_capped=capped
        )
        row.refresh_from_db()
        return row

    def test_a_capped_list_says_how_much_was_read(self):
        row = self.walked(self.film("Dune"), self.film("Alien"), total=1500, capped=True)

        body = self.page(row).content.decode()

        self.assertIn("This list holds 1500 items; only the first 2 were loaded.", body)
        self.assertNotIn("Still loading", body)

    def test_a_list_whose_pages_could_not_be_read_says_so(self):
        for tries, said in (
            (REMOTE_LIST_READ_TRIES, "40 titles could not be read from remote.example."),
            (REMOTE_LIST_READ_TRIES - 1, "Still loading"),
        ):
            with self.subTest(tries=tries):
                FediRemoteList.objects.all().delete()
                FediRemoteActivity.objects.all().delete()
                row = self.walked(total=40, tries=tries)

                body = self.page(row).content.decode()

                self.assertIn(said, body)
                self.assertNotIn("were loaded", body)

    def test_a_list_read_to_its_end_short_of_its_total_claims_no_cap(self):
        row = self.walked(self.film("Dune"), self.film("Alien"), total=3)

        body = self.page(row).content.decode()

        self.assertIn("1 title could not be read from remote.example.", body)
        self.assertNotIn("were loaded", body)

    def test_titles_that_never_came_are_not_passed_off_as_a_cap(self):
        offsite = self.kept(1, first="https://cdn.remote-other.example/items?page=1", totalItems=40)
        short = self.kept(2, titles=1, totalItems=12)
        self.file(short, self.film("Dune"))

        self.assertContains(self.page(offsite), "40 titles could not be read from remote.example.")
        self.assertContains(self.page(short), "11 titles could not be read from remote.example.")
        self.assertNotContains(self.page(offsite), "were loaded")
        self.assertNotContains(self.page(short), "were loaded")

    def test_the_reader_sees_their_own_grades_and_viewings(self):
        row = self.kept(titles=2)
        dune, alien = self.film("Dune"), self.film("Alien")
        self.file(row, dune, alien)
        seen = timezone.now() - timedelta(days=2)
        Watched.objects.create(user=self.alice, movie=alien, watched_date=seen, rating=4.5)

        response = self.page(row, self.alice, "?sort=rating")
        cards = {card["title"]: card for card in response.context["page_obj"]}

        self.assertEqual(self.titles(response), ["Alien", "Dune"])
        self.assertEqual(
            (cards["Alien"]["rating"], cards["Alien"]["seen"]), (4.5, timezone.localdate(seen))
        )
        self.assertEqual((cards["Dune"]["rating"], cards["Dune"]["seen"]), (None, None))
        self.assertIn("rating", [option["key"] for option in response.context["shelf"]["options"]])
        self.assertContains(response, "Your rating")
        self.assertNotIn("rating", [o["key"] for o in self.page(row).context["shelf"]["options"]])

    def test_a_page_of_a_hundred_titles_costs_a_fixed_number_of_queries(self):
        few = self.kept(1, titles=4)
        self.file(few, self.film(), self.film(), self.series(), self.series())
        many = self.kept(2, titles=100)
        self.file(many, *[self.film() if n % 2 else self.series() for n in range(100)])

        cost_few = self.queries(lambda: self.page(few, self.alice))
        cost_many = self.queries(lambda: self.page(many, self.alice))

        self.assertEqual(len(self.page(many).context["page_obj"]), 100)
        self.assertEqual(cost_many, cost_few)

    def test_spoiler_marks_are_folded_in_notes_and_description(self):
        row = self.kept(
            items=[item(work(1), "Wait for <the end> >!the dog dies"), item(work(2))],
            content="Slow ones. >!All of them end badly.!< Mostly.",
        )
        self.file(row, self.film("Dune"), self.film("Alien"))
        fold = '<details class="spoiler"><summary>Spoiler</summary>{}</details>'

        page = self.page(row).content.decode()
        tab = self.tab().content.decode()

        self.assertIn("Slow ones. " + fold.format("All of them end badly.") + " Mostly.", page)
        self.assertIn("Wait for &lt;the end&gt; " + fold.format("the dog dies"), page)
        self.assertNotIn(">!", page)
        self.assertIn(fold.format("All of them end badly."), tab)

    def test_the_page_leads_to_its_post_and_its_report(self):
        row = self.kept()
        carrier = FediRemoteActivity.objects.get(object_id=row.note_id)

        page = self.page(row, self.alice)
        post = self.client.get(reverse("remote_note", args=[carrier.pk]))

        self.assertContains(page, f'href="{reverse("remote_note", args=[carrier.pk])}"')
        self.assertContains(page, "Replies and reactions")
        self.assertContains(page, f'href="{row.href}"')
        self.assertContains(
            page, reverse("report_account") + f"?post={quote(row.note_id, safe='')}"
        )
        self.assertContains(
            post, reverse("report_account") + f"?post={quote(row.note_id, safe='')}"
        )

    def test_a_followers_list_and_its_post_are_read_by_followers_alone(self):
        row = self.kept(1, to=[FOLLOWERS], cc=[])
        carrier = FediRemoteActivity.objects.get(object_id=row.note_id)
        carrier.audience = row.audience
        carrier.save(update_fields=["audience"])

        self.assertTrue(may_read_list(row, self.alice))
        self.assertFalse(may_read_list(row, self.dave))
        self.assertFalse(may_read_list(row, None))
        self.assertEqual(carrier_post(row, self.alice), carrier.pk)
        self.assertIsNone(carrier_post(row, self.dave))

    def test_reading_the_page_makes_no_request_elsewhere(self):
        row = self.kept(first=ITEMS_URL, totalItems=40)
        states = FediRemoteState.objects.count()

        with (
            patch("fedi.tasks._queue") as queued,
            patch("socket.getaddrinfo", side_effect=AssertionError("resolved a host")) as resolved,
        ):
            self.assertEqual(self.page(row, self.alice).status_code, 200)

        queued.assert_not_called()
        resolved.assert_not_called()
        self.assertEqual(FediRemoteState.objects.count(), states)

    def test_an_unlisted_list_is_kept_out_of_search_engines(self):
        unlisted = self.kept(1, to=[FOLLOWERS], cc=[AS_PUBLIC])
        followers = self.kept(2, to=[FOLLOWERS], cc=[])
        public = self.kept(3)

        self.assertEqual(self.page(unlisted)["X-Robots-Tag"], "noindex")
        self.assertEqual(self.page(followers, self.alice)["X-Robots-Tag"], "noindex")
        self.assertNotIn("X-Robots-Tag", self.page(public))

    def test_a_lists_tab_drawing_an_unlisted_list_is_kept_out_of_search_engines(self):
        self.kept(1)
        self.assertNotIn("X-Robots-Tag", self.tab())

        self.kept(2, name="My therapy films", to=[FOLLOWERS], cc=[AS_PUBLIC])
        tab = self.tab()

        self.assertContains(tab, "My therapy films")
        self.assertEqual(tab["X-Robots-Tag"], "noindex")

    def test_a_peers_activity_drawing_an_unlisted_post_is_kept_out_of_search_engines(self):
        profile = reverse("remote_profile", args=["remote.example", "bob"])
        self.kept(1)
        self.assertNotIn("X-Robots-Tag", self.client.get(profile))

        self.kept(2, name="My therapy films", to=[FOLLOWERS], cc=[AS_PUBLIC])
        activity = self.client.get(profile)
        FediRemoteActivity.objects.update(action="watched")
        shelf = self.client.get(profile + "?tab=watched&view=activity")

        for response in (activity, shelf):
            self.assertContains(response, "My therapy films")
            self.assertEqual(response["X-Robots-Tag"], "noindex")

    def test_an_answer_drawing_an_unlisted_list_above_it_is_kept_out_of_search_engines(self):
        for index, addressing, robots in (
            (1, {}, None),
            (2, {"to": [FOLLOWERS], "cc": [AS_PUBLIC]}, "noindex"),
        ):
            with self.subTest(robots=robots):
                answered = self.kept(index, name=f"List {index}", **addressing)
                note = {
                    "id": f"https://remote.example/notes/answer-{index}",
                    "type": "Note",
                    "attributedTo": BOB,
                    "content": "<p>So good</p>",
                    "inReplyTo": answered.note_id,
                    "to": [AS_PUBLIC],
                    "cc": [FOLLOWERS],
                }
                ap_id = f"https://remote.example/activities/answer-{index}"
                answer = FediRemoteActivity.objects.create(
                    remote_actor=self.bob,
                    ap_id=ap_id,
                    type="Create",
                    payload={
                        "id": ap_id,
                        "type": "Create",
                        "actor": BOB,
                        "to": note["to"],
                        "cc": note["cc"],
                        "object": note,
                    },
                )

                response = self.client.get(reverse("remote_note", args=[answer.pk]))

                self.assertContains(response, f"List {index}")
                self.assertEqual(response.get("X-Robots-Tag"), robots)

    def test_an_answer_names_an_unlisted_list_only_where_search_engines_do_not_read(self):
        carol = FediRemoteActor.objects.create(
            id=CAROL,
            username="carol",
            host="remote.example",
            is_moviebuff=True,
            last_synced_at=timezone.now(),
            outbox_complete=True,
        )
        for index, addressing in ((1, {}), (2, {"to": [FOLLOWERS], "cc": [AS_PUBLIC]})):
            answered = self.kept(index, name=f"Answered list {index}", **addressing)
            note = {
                "id": f"https://remote.example/notes/carol-{index}",
                "type": "Note",
                "attributedTo": CAROL,
                "content": f"<p>Answer {index}</p>",
                "inReplyTo": answered.note_id,
                "to": [AS_PUBLIC],
                "cc": [f"{CAROL}/followers"],
            }
            ap_id = f"https://remote.example/activities/carol-{index}"
            FediRemoteActivity.objects.create(
                remote_actor=carol,
                ap_id=ap_id,
                type="Create",
                payload={
                    "id": ap_id,
                    "type": "Create",
                    "actor": CAROL,
                    "to": note["to"],
                    "cc": note["cc"],
                    "object": note,
                },
            )
        profile = reverse("remote_profile", args=["remote.example", "carol"])

        for reader, unlisted_named in ((None, False), (self.alice, True)):
            with self.subTest(reader=reader):
                self.as_reader(reader)
                response = self.client.get(profile)

                self.assertContains(response, "Answer 2")
                self.assertContains(response, "Answered list 1")
                if unlisted_named:
                    self.assertContains(response, "Answered list 2")
                else:
                    self.assertNotContains(response, "Answered list 2")

    def a_post_claiming(self, note_id, *, sender):
        """Store a post by ``sender`` whose note claims the address ``note_id``."""
        author = FediRemoteActor.objects.get_or_create(
            id=sender, defaults={"username": "eve", "host": "remote.example"}
        )[0]
        payload = list_post(9, author=sender)
        payload["object"]["id"] = note_id
        return FediRemoteActivity.objects.create(
            remote_actor=author, ap_id=payload["id"], type="Create", payload=payload
        )

    def test_a_post_claiming_another_accounts_list_post_is_not_drawn_as_that_list(self):
        row = self.kept(to=[FOLLOWERS], cc=[], titles=1)
        self.file(row, self.film("Secret film"))
        forged = self.a_post_claiming(row.note_id, sender="https://remote.example/users/eve")

        body = self.client.get(reverse("remote_note", args=[forged.pk])).content.decode()

        self.assertNotIn("Secret film", body)
        self.assertNotIn(row.get_absolute_url(), body)

    def test_a_peers_post_claiming_one_of_our_addresses_is_not_drawn_as_our_list(self):
        forged = self.a_post_claiming("https://example.com/notes/x", sender=BOB)
        forged.payload["object"]["relatedWith"][0].update(
            href="https://example.com/lists/5/", name="Alice's private picks", totalItems=9999
        )
        forged.save()

        body = self.client.get(reverse("remote_note", args=[forged.pk])).content.decode()

        self.assertNotIn('href="/lists/5/"', body)
        self.assertNotIn("9999", body)

    def test_a_card_names_a_peers_list_as_its_page_does(self):
        blank = self.kept(1, titles=1, name="  \x07  ")
        self.file(blank, self.film("Dune"))
        long = self.kept(2, titles=1, name="\x07Rainy " + "!" * 300)
        self.file(long, self.film("Alien"))
        unseen = self.kept(3, titles=1, name="\u200b\x85\u2060")
        self.file(unseen, self.film("Heat"))
        self.as_reader(self.alice)

        body = self.client.get(reverse("subscribed_timeline")).content.decode()

        self.assertIn(f'<a href="{blank.get_absolute_url()}">{blank.list_id}</a>', body)
        self.assertIn(f'<a href="{long.get_absolute_url()}">{long.name}</a>', body)
        self.assertIn(f'<a href="{unseen.get_absolute_url()}">{unseen.list_id}</a>', body)
        self.assertEqual(len(long.name), 255)
        self.assertNotIn("\x07", body)

    def test_a_card_says_what_a_peers_list_holds_besides_films_and_series(self):
        other = ListItemUnmatched.OTHER
        books = self.kept(1, titles=3, name="Books I love")
        self.file(books, other, other, other)
        mixed = self.kept(2, titles=3, name="Mixed")
        self.file(mixed, self.film("Dune"), other, other)
        self.as_reader(self.alice)
        said = (
            "{} other items on this list are not movies or whole series and stay on remote.example."
        )

        body = self.client.get(reverse("subscribed_timeline")).content.decode()
        self.include_other_topics()
        everything = self.client.get(reverse("subscribed_timeline")).content.decode()

        self.assertIn(said.format(2), body)
        self.assertIn("1 title", body)
        # A list of books alone is about no title: only there for whoever asks for everything.
        self.assertNotIn(said.format(3), body)
        self.assertIn(said.format(3), everything)

    def test_a_tab_row_says_what_a_peers_list_holds_besides_films_and_series(self):
        other = ListItemUnmatched.OTHER
        self.file(self.kept(1, titles=3, name="Books I love"), other, other, other)

        self.assertContains(
            self.tab(),
            "3 other items on this list are not movies or whole series and stay on remote.example.",
        )

    def test_a_card_and_a_tab_row_say_what_could_not_be_read(self):
        self.walked(total=40, tries=REMOTE_LIST_READ_TRIES)
        unreadable = ListItemUnmatched.UNREADABLE
        self.file(self.kept(2, titles=4, name="Grim ones"), *[unreadable] * 4)
        self.as_reader(self.alice)
        # Neither holds a title read here, so the feed draws them only when asked for everything.
        self.include_other_topics()

        card = self.client.get(reverse("subscribed_timeline")).content.decode()
        tab = self.tab(self.alice).content.decode()

        for body in (card, tab):
            self.assertIn("40 titles could not be read from remote.example.", body)
            self.assertIn("4 titles could not be read from remote.example.", body)

    def test_an_answer_names_the_list_it_answers_as_plain_text(self):
        post = list_post(name=" \x07Rainy\x00 Sunday \n")["object"]

        self.assertEqual(note_title(post), "Rainy Sunday")

    def test_a_warning_over_a_list_post_covers_its_name_outside_the_card_too(self):
        payload = list_post(name="Grim ones", items=[])
        payload["object"]["summary"] = "Violence"
        absorb_list_note(self.bob, payload)
        post = FediRemoteActivity.objects.create(
            remote_actor=self.bob, ap_id=payload["id"], type=payload["type"], payload=payload
        )

        body = self.client.get(reverse("remote_note", args=[post.pk])).content.decode()

        fold = body.index('<details class="activity-spoiler"')
        self.assertIn("Grim ones", body[fold:])
        self.assertNotIn("Grim ones", body[:fold])
        self.assertEqual(note_title(payload["object"]), "")
        self.assertEqual(note_title(list_post(name="Grim ones")["object"]), "Grim ones")

    def fold(self, body):
        """Return the first warning's fold in ``body``, nested <details> included."""
        start = body.index('<details class="activity-spoiler')
        depth = 0
        for tag in re.finditer(r"<details\b|</details>", body[start:]):
            depth += 1 if tag.group() != "</details>" else -1
            if not depth:
                return body[start : start + tag.start()]
        raise AssertionError("the warning's fold is never closed")

    def test_a_warning_over_a_list_post_folds_its_row_and_keeps_its_name_out_of_its_title(self):
        payload = list_post(
            1,
            name="Grim ones",
            list_id="https://remote.example/lists/1/",
            content="Bleak.",
            items=[item(work(1))],
        )
        payload["object"]["summary"] = "<p>Violence</p>"
        warned = absorb_list_note(self.bob, payload)
        FediRemoteActivity.objects.create(
            remote_actor=self.bob, ap_id=payload["id"], type=payload["type"], payload=payload
        )
        self.file(warned, self.film("Under the fold"))
        unwarned = self.kept(2, name="Sunny ones")

        tab = self.tab().content.decode()
        page = self.page(warned).content.decode()

        fold = self.fold(tab)
        for words in ("Violence", "Grim ones", "Bleak.", "Under the fold"):
            self.assertIn(words, fold)
            self.assertNotIn(words, tab.replace(fold, ""))
        self.assertIn("Sunny ones", tab.replace(fold, ""))
        title = page[page.index("<title>") : page.index("</title>")]
        self.assertNotIn("Grim ones", title)
        self.assertIn("A list by @bob@remote.example", title)
        fold = self.fold(page)
        self.assertIn("Grim ones", fold)
        self.assertNotIn("Grim ones", page.replace(fold, ""))
        self.assertNotIn("Bleak.", page.replace(fold, ""))
        self.assertIn("<title>Sunny ones", self.page(unwarned).content.decode())

    def warned_list(self, *films):
        """Hold a list under a warning, its titles filed under ``films``, each with a note."""
        payload = list_post(
            1,
            name="Grim ones",
            list_id="https://remote.example/lists/1/",
            content="Bleak.",
            items=[item(work(n), "Grim note words") for n in range(len(films))],
        )
        payload["object"]["summary"] = "<p>Violence</p>"
        row = absorb_list_note(self.bob, payload)
        self.file(row, *films)
        FediRemoteListItem.objects.filter(list=row).update(note="Grim note words")
        return row

    def test_a_warning_over_a_list_post_folds_the_entries_of_its_page(self):
        film = self.film("Under the fold", year=1990, genres=["Drama"])
        warned = self.warned_list(film, self.film("Also under", year=2001, genres=["Comedy"]))
        unwarned = self.kept(2, name="Sunny ones", items=[item(work(9), "Sunny note words")])
        self.file(unwarned, self.film("In the open"))
        FediRemoteListItem.objects.filter(list=unwarned).update(note="Sunny note words")

        for reader in (None, self.alice):
            with self.subTest(reader=reader):
                page = self.page(warned, reader).content.decode()
                fold = self.fold(page)
                self.assertIn('<details class="activity-spoiler">', page)
                for words in (
                    "Under the fold",
                    "Grim note words",
                    film.poster_url_card,
                    'class="shelf-controls"',
                    "list-entries",
                ):
                    self.assertIn(words, fold)
                    self.assertNotIn(words, page.replace(fold, ""))

                page = self.page(unwarned, reader).content.decode()
                self.assertNotIn("activity-spoiler", page)
                self.assertIn('<div class="list-entry-note small">Sunny note words</div>', page)

    def test_a_warned_lists_page_opens_its_fold_once_the_reader_has_been_through_it(self):
        warned = self.warned_list(
            self.film("Under the fold", year=1990, genres=["Drama"]),
            self.film("Also under", year=2001, genres=["Comedy"]),
        )
        opening = '<details class="activity-spoiler"'

        self.assertIn(f"{opening}>", self.page(warned).content.decode())
        self.assertIn(f"{opening}>", self.page(warned, query="?utm_source=feed").content.decode())
        for query in (
            "?sort=title",
            "?order=desc",
            "?genre=Drama",
            "?decade=1990",
            "?sort=&decade=1990",
        ):
            with self.subTest(query=query):
                page = self.page(warned, query=query).content.decode()
                self.assertIn(f"{opening} open>", page)
                self.assertIn("Grim note words", self.fold(page))
        with patch("fedi.views_lists.LIST_ROWS_PER_PAGE", 1):
            self.assertIn(f"{opening} open>", self.page(warned, query="?page=2").content.decode())

    def test_showing_a_warned_list_whole_again_keeps_its_fold_open(self):
        warned = self.warned_list(
            self.film("Under the fold", year=1990, genres=["Drama"]),
            self.film("Also under", year=2001, genres=["Comedy"]),
        )
        unwarned = self.kept(2, titles=2, name="Sunny ones")
        self.file(
            unwarned,
            self.film("Sunny drama", year=1990, genres=["Drama"]),
            self.film("Sunny comedy", year=2001, genres=["Comedy"]),
        )
        nothing = "?decade=1990&genre=Comedy&sort=title&order=desc"

        page = self.page(warned, query=nothing).content.decode()
        self.assertIn("Nothing on this list matches", self.fold(page))
        self.assertIn(f'href="{warned.get_absolute_url()}?sort=title&amp;order=desc"', page)
        self.assertIn(
            f'<a href="{unwarned.get_absolute_url()}">Show the whole list',
            self.page(unwarned, query=nothing).content.decode(),
        )

    def test_a_warned_lists_marker_waits_to_be_seen_and_an_unwarned_ones_to_be_reached(self):
        warned = self.warned_list(self.film("One"), self.film("Two"), self.film("Three"))
        unwarned = self.kept(2, titles=3, name="Sunny ones")
        self.file(unwarned, self.film("Four"), self.film("Five"), self.film("Six"))

        with patch("fedi.views_lists.LIST_ROWS_PER_PAGE", 1):
            whole = self.page(warned).content.decode()
            slice_of_it = self.client.get(
                warned.get_absolute_url() + "?page=2", headers={"HX-Request": "true"}
            ).content.decode()
            sunny = self.page(unwarned).content.decode()

        self.assertIn('hx-trigger="intersect once"', self.fold(whole))
        self.assertNotIn("<details", slice_of_it)
        self.assertIn('hx-trigger="intersect once"', slice_of_it)
        self.assertIn('hx-trigger="revealed"', sunny)

    def test_a_feed_page_of_peers_list_cards_costs_the_same_whatever_their_number(self):
        films = [self.film(f"Film {n}") for n in range(6)]
        self.file(self.kept(1, titles=6, name="The first list"), *films)

        def feed():
            self.as_reader(self.alice)
            return self.client.get(reverse("subscribed_timeline"))

        few = self.queries(feed)
        for index in range(2, 7):
            self.file(self.kept(index, titles=6), *films)
        many = self.queries(feed)

        body = feed().content.decode()
        first = FediRemoteList.objects.get(name="The first list")
        self.assertEqual(many, few)
        self.assertIn(f'href="{first.get_absolute_url()}"', body)
        self.assertIn("created a list", body)
