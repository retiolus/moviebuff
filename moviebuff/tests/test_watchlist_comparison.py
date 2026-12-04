"""Reading somebody else's watchlist against one's own, to choose what to watch together."""

from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from fedi.audience import Visibility
from fedi.models import FediBlock, FediFollowing, FediRemoteActivity, FediRemoteActor
from movies.models import Movie, Watchlist
from tv.models import TvSeason, TvShow, TvWatchlist

PEER = "https://remote.example/actors/bob"


def keys(cards):
    return [card["key"] for card in cards]


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class MemberWatchlistComparisonTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.reader = User.objects.create_user(username="alice", password="pwd")
        cls.owner = User.objects.create_user(username="bob", password="pwd")
        movie = Movie.objects.create
        cls.both = movie(tmdb_id=1, title="Both want it", tmdb_poster_path="/b.jpg")
        cls.theirs = movie(tmdb_id=2, title="Only Bob", tmdb_poster_path="/t.jpg")
        cls.mine = movie(tmdb_id=3, title="Only Alice", tmdb_poster_path="/m.jpg")
        cls.hidden = movie(tmdb_id=4, title="Bob keeps it to his followers")
        cls.secret = movie(tmdb_id=5, title="Bob keeps it to himself")
        cls.show = TvShow.objects.create(tmdb_id=10, title="A series both want")
        for title in (cls.both, cls.mine, cls.hidden, cls.secret):
            Watchlist.objects.create(user=cls.reader, movie=title)
        Watchlist.objects.create(user=cls.owner, movie=cls.both)
        Watchlist.objects.create(user=cls.owner, movie=cls.theirs)
        Watchlist.objects.create(user=cls.owner, movie=cls.hidden, visibility=Visibility.FOLLOWERS)
        Watchlist.objects.create(user=cls.owner, movie=cls.secret, visibility=Visibility.DIRECT)
        TvWatchlist.objects.create(user=cls.reader, show=cls.show)
        TvWatchlist.objects.create(user=cls.owner, show=cls.show)
        cls.url = reverse("actor", args=["bob"]) + "?tab=watchlist"

    def setUp(self):
        self.client.force_login(self.reader)

    def test_what_both_want_comes_first_with_what_each_side_holds(self):
        resp = self.client.get(self.url)

        comparison = resp.context["comparison"]
        self.assertEqual(keys(comparison["strip"]), [f"tv-{self.show.id}", f"movie-{self.both.id}"])
        self.assertEqual(comparison["counts"], {"common": 2, "theirs": 1, "yours": 3})
        self.assertEqual(comparison["asked"], "")
        self.assertContains(resp, "In common with you")
        self.assertContains(resp, 'href="?tab=watchlist&amp;compare=yours"')
        # The grid under it is still the whole of what Bob lets Alice see.
        self.assertEqual(len(resp.context["page_obj"].object_list), 3)

    def test_each_side_is_an_address_the_grid_reads(self):
        for side, expected in (
            ("common", {f"tv-{self.show.id}", f"movie-{self.both.id}"}),
            ("theirs", {f"movie-{self.theirs.id}"}),
            (
                "yours",
                {f"movie-{self.mine.id}", f"movie-{self.hidden.id}", f"movie-{self.secret.id}"},
            ),
        ):
            with self.subTest(side=side):
                resp = self.client.get(f"{self.url}&compare={side}")

                self.assertEqual(set(keys(resp.context["page_obj"].object_list)), expected)
                self.assertEqual(resp.context["comparison"]["asked"], side)
                self.assertContains(resp, f'compare={side}" aria-current="page">')
                self.assertContains(resp, f'name="compare" value="{side}"')
                # The tab still counts Bob's watchlist, not the side of it.
                self.assertEqual(resp.context["counts"]["watchlist"], 3)

    def test_what_bob_keeps_from_alice_is_on_her_side_alone_and_counted_nowhere_else(self):
        resp = self.client.get(f"{self.url}&compare=common")
        common = keys(resp.context["page_obj"].object_list)

        self.assertNotIn(f"movie-{self.hidden.id}", common)
        self.assertNotIn(f"movie-{self.secret.id}", common)
        self.assertEqual(resp.context["comparison"]["counts"]["common"], 2)

    def test_a_follower_compares_with_what_bob_shows_his_followers(self):
        FediFollowing.objects.create(
            actor=self.reader.fediactor,
            remote_actor_id=self.owner.fediactor.actor_id,
            state=FediFollowing.ACCEPTED,
        )

        resp = self.client.get(f"{self.url}&compare=common")

        self.assertIn(f"movie-{self.hidden.id}", keys(resp.context["page_obj"].object_list))
        self.assertNotIn(f"movie-{self.secret.id}", keys(resp.context["page_obj"].object_list))
        self.assertEqual(
            resp.context["comparison"]["counts"], {"common": 3, "theirs": 1, "yours": 2}
        )

    def test_neither_the_owner_nor_a_visitor_is_offered_a_comparison(self):
        for who in ("owner", "anonymous"):
            with self.subTest(who=who):
                self.client.logout()
                if who == "owner":
                    self.client.force_login(self.owner)
                resp = self.client.get(f"{self.url}&compare=common")

                self.assertIsNone(resp.context["comparison"])
                self.assertNotContains(resp, "In common with you")
                self.assertEqual(
                    len(resp.context["page_obj"].object_list), 5 if who == "owner" else 3
                )

    def test_nothing_in_common_offers_no_comparison_and_reads_the_whole_watchlist(self):
        stranger = get_user_model().objects.create_user(username="carol", password="pwd")
        Watchlist.objects.create(user=stranger, movie=Movie.objects.create(title="Nobody else"))
        self.client.force_login(stranger)

        resp = self.client.get(f"{self.url}&compare=yours")

        self.assertIsNone(resp.context["comparison"])
        self.assertEqual(len(resp.context["page_obj"].object_list), 3)

    def test_a_side_with_nothing_on_it_is_not_offered(self):
        Watchlist.objects.filter(
            user=self.reader, movie__in=[self.mine, self.hidden, self.secret]
        ).delete()

        resp = self.client.get(f"{self.url}&compare=yours")

        self.assertEqual(resp.context["comparison"]["counts"]["yours"], 0)
        self.assertEqual(resp.context["comparison"]["asked"], "")
        self.assertNotContains(resp, 'href="?tab=watchlist&amp;compare=yours"')

    def test_a_block_between_them_leaves_nothing_to_compare(self):
        FediBlock.objects.create(
            actor=self.reader.fediactor, remote_actor_id=self.owner.fediactor.actor_id
        )

        resp = self.client.get(self.url)

        self.assertIsNone(resp.context.get("comparison"))
        self.assertNotContains(resp, "In common with you")

    def test_a_side_keeps_how_the_grid_is_read_and_the_grid_keeps_the_side(self):
        resp = self.client.get(f"{self.url}&sort=title&order=asc&page=1&compare=common&kind=movie")

        self.assertEqual(keys(resp.context["page_obj"].object_list), [f"movie-{self.both.id}"])
        self.assertContains(
            resp,
            'href="?tab=watchlist&amp;sort=title&amp;order=asc&amp;kind=movie&amp;compare=yours"',
        )
        self.assertContains(
            resp, 'href="?tab=watchlist&amp;sort=title&amp;order=asc&amp;kind=movie"'
        )

    def test_scrolling_a_side_stays_on_that_side(self):
        for index in range(13):
            title = Movie.objects.create(tmdb_id=200 + index, title=f"Shared {index:02}")
            Watchlist.objects.create(user=self.reader, movie=title)
            Watchlist.objects.create(user=self.owner, movie=title)

        first = self.client.get(f"{self.url}&compare=common&sort=title&order=asc")
        self.assertIn("compare=common", first.context["next_page_url"])
        more = self.client.get(first.context["next_page_url"], headers={"hx-request": "true"})

        self.assertEqual(
            [card["title"] for card in more.context["page_obj"].object_list],
            ["Shared 10", "Shared 11", "Shared 12"],
        )
        self.assertNotContains(more, "In common with you")

    def test_a_season_on_the_list_stands_for_its_series_and_a_removed_entry_for_nothing(self):
        TvWatchlist.objects.filter(user=self.reader, show=self.show).delete()
        TvWatchlist.objects.create(
            user=self.reader, season=TvSeason.objects.create(show=self.show, season_number=2)
        )
        Watchlist.objects.filter(user=self.reader, movie=self.both).update(
            removed_at=timezone.now()
        )

        resp = self.client.get(f"{self.url}&compare=common")

        self.assertEqual(keys(resp.context["page_obj"].object_list), [f"tv-{self.show.id}"])
        self.assertEqual(resp.context["comparison"]["counts"]["theirs"], 2)

    # Outside the recap's window, whose banner reads more.
    @patch("recap.context_processors.banner", lambda user, today: None)
    def test_a_comparison_costs_a_fixed_number_of_queries(self):
        for side in ("", "&compare=yours"):
            with self.subTest(side=side):
                self.client.get(self.url + side)
                with self.assertNumQueries(QUERIES_FOR_A_COMPARED_WATCHLIST[side]):
                    self.client.get(self.url + side)
        for index in range(6):
            title = Movie.objects.create(tmdb_id=100 + index, title=f"Shared {index}")
            Watchlist.objects.create(user=self.reader, movie=title)
            Watchlist.objects.create(user=self.owner, movie=title)
            show = TvShow.objects.create(tmdb_id=100 + index, title=f"Shared series {index}")
            TvWatchlist.objects.create(user=self.reader, show=show)
            TvWatchlist.objects.create(user=self.owner, show=show)
        for side in ("", "&compare=yours"):
            with (
                self.subTest(side=side),
                self.assertNumQueries(QUERIES_FOR_A_COMPARED_WATCHLIST[side]),
            ):
                self.client.get(self.url + side)


# Independent of either watchlist's size; the reader's own cards are drawn only for "yours".
QUERIES_FOR_A_COMPARED_WATCHLIST = {"": 38, "&compare=yours": 43}


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class PeerWatchlistComparisonTests(TestCase):
    """An account on another server is compared with what its entries left here."""

    @classmethod
    def setUpTestData(cls):
        cls.reader = get_user_model().objects.create_user(username="alice", password="pwd")
        cls.peer = FediRemoteActor.objects.create(
            id=PEER,
            username="bob",
            host="remote.example",
            is_moviebuff=True,
            last_synced_at=timezone.now(),
        )
        cls.both = Movie.objects.create(tmdb_id=1, title="Both want it")
        cls.theirs = Movie.objects.create(tmdb_id=2, title="Only Bob")
        cls.hidden = Movie.objects.create(tmdb_id=3, title="Bob's followers only")
        for title in (cls.both, cls.hidden):
            Watchlist.objects.create(user=cls.reader, movie=title)
        for index, (title, to) in enumerate(
            (
                (cls.both, ["https://www.w3.org/ns/activitystreams#Public"]),
                (cls.theirs, ["https://www.w3.org/ns/activitystreams#Public"]),
                (cls.hidden, [f"{PEER}/followers"]),
            )
        ):
            payload = {
                "id": f"{PEER}/act/{index}",
                "type": "Create",
                "actor": PEER,
                "to": to,
                "object": {
                    "id": f"{PEER}/note/{index}",
                    "type": "Note",
                    "attributedTo": PEER,
                    "to": to,
                    "content": "Added to watchlist",
                    "movie": {"tmdb_id": title.tmdb_id},
                },
            }
            FediRemoteActivity.objects.create(
                remote_actor=cls.peer, ap_id=payload["id"], type="Create", payload=payload
            )
        cls.url = reverse("remote_profile", args=["remote.example", "bob"]) + "?tab=watchlist"

    def setUp(self):
        self.client.force_login(self.reader)

    def test_a_peer_is_compared_with_what_reached_this_server_for_the_reader(self):
        resp = self.client.get(self.url)

        comparison = resp.context["comparison"]
        self.assertEqual(keys(comparison["strip"]), [f"movie-{self.both.id}"])
        # Bob's followers-only entry reached this server, but not for Alice.
        self.assertEqual(comparison["counts"], {"common": 1, "theirs": 1, "yours": 1})
        self.assertContains(resp, "In common with you")

        resp = self.client.get(f"{self.url}&compare=theirs")
        self.assertEqual(keys(resp.context["page_obj"].object_list), [f"movie-{self.theirs.id}"])

    def test_a_follower_of_the_peer_compares_with_what_reached_them(self):
        FediFollowing.objects.create(
            actor=self.reader.fediactor, remote_actor_id=PEER, state=FediFollowing.ACCEPTED
        )

        resp = self.client.get(self.url)

        self.assertEqual(
            resp.context["comparison"]["counts"], {"common": 2, "theirs": 1, "yours": 0}
        )
        self.assertNotContains(resp, 'href="?tab=watchlist&amp;compare=yours"')

    def test_other_shelves_of_a_peer_are_not_compared(self):
        resp = self.client.get(self.url.replace("watchlist", "watched"))

        self.assertIsNone(resp.context.get("comparison"))
