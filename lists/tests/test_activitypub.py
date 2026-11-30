"""A list as another server reads it: its address as a ``Shelf``, and its titles.

Read by a follower from afar, a stranger, and servers signing as themselves or not at all.
"""

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse

from fedi.keys import remember_key
from fedi.models import FediBlocking, FediFollower, FediRemoteKey
from fedi.services.domains import SUSPEND, block_domain
from fedi.tests.fakes import APeer
from fedi.utils import absolute_url, ap_time
from fedi.utils_actor import ensure_activitypub_identity
from lists.models import List, ListEntry, Visibility
from lists.services import entry_add, list_delete
from movies.models import Movie
from tv.models import TvShow
from users.models import UserProfile

AS2 = "application/activity+json"
BOB = APeer("https://peer.example/users/bob")
CAROL = APeer("https://other.example/users/carol")
# An actor id written with its trailing slash, as some servers write theirs.
DAVE = APeer("https://third.example/users/dave/")
# A server signing as itself, as NeoDB's instance actor does: it follows nobody.
SERVER = APeer("https://peer.example/actor")


def varies_on(response) -> set[str]:
    return {name.strip() for name in response.get("Vary", "").split(",")}


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class AListAsAnotherServerReadsItTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.alice = User.objects.create_user("alice", password="pass-for-tests")
        ensure_activitypub_identity(cls.alice, expose=True)
        cls.film = Movie.objects.create(tmdb_id=129, title="Spirited Away")
        cls.series = TvShow.objects.create(tmdb_id=1396, title="Breaking Bad")
        cls.lists = {
            visibility: cls.made(visibility)
            for visibility in (
                Visibility.PUBLIC,
                Visibility.UNLISTED,
                Visibility.FOLLOWERS,
                Visibility.PRIVATE,
            )
        }
        # Bob's row is spelled with the slash his signature leaves off.
        FediFollower.objects.create(
            actor=cls.alice.fediactor,
            remote_actor_id=f"{BOB.actor_id}/",
            inbox=f"{BOB.actor_id}/inbox",
            state=FediFollower.ACCEPTED,
        )
        for peer in (BOB, CAROL, DAVE, SERVER):
            remember_key(peer.key_id, peer.actor_id, peer.public_key_pem)

    @classmethod
    def made(cls, visibility, title="Films for a rainy day"):
        lst = List.objects.create(owner=cls.alice, title=title, visibility=visibility)
        ListEntry.objects.create(list=lst, movie=cls.film, position=0)
        ListEntry.objects.create(list=lst, show=cls.series, position=1, note="Season one only.")
        return lst

    def setUp(self):
        cache.clear()

    def addresses(self, list_id):
        return (
            reverse("list_detail", args=[list_id]),
            reverse("list_items", args=[list_id]),
            f"{reverse('list_items', args=[list_id])}?page=1",
        )

    def get(self, path, peer=None):
        headers = peer.signs(path) if peer else {"HTTP_ACCEPT": AS2}
        return self.client.get(path, **headers)

    def assert_read(self, lst, peer=None):
        for path in self.addresses(lst.pk):
            with self.subTest(path=path, peer=peer and peer.actor_id):
                answer = self.get(path, peer)
                self.assertEqual(answer.status_code, 200)
                self.assertTrue(answer["Content-Type"].startswith(AS2))

    def assert_not_found(self, lst_id, peer=None):
        for path in self.addresses(lst_id):
            with self.subTest(path=path, peer=peer and peer.actor_id):
                self.assertEqual(self.get(path, peer).status_code, 404)

    def test_a_public_list_answers_its_shelf_to_anybody(self):
        lst = self.lists[Visibility.PUBLIC]

        for peer in (None, BOB, CAROL, SERVER):
            self.assert_read(lst, peer)
        shelf = self.get(reverse("list_detail", args=[lst.pk])).json()
        self.assertEqual(shelf["type"], "Shelf")
        self.assertEqual(shelf["id"], absolute_url(lst.get_absolute_url()))

    def test_an_unlisted_list_answers_its_shelf_to_anybody(self):
        for peer in (None, BOB, CAROL, SERVER):
            self.assert_read(self.lists[Visibility.UNLISTED], peer)

    def test_a_followers_list_answers_a_signed_accepted_follower_under_either_spelling(self):
        lst = self.lists[Visibility.FOLLOWERS]
        FediFollower.objects.create(
            actor=self.alice.fediactor,
            remote_actor_id=DAVE.actor_id.rstrip("/"),
            inbox=f"{DAVE.actor_id}inbox",
            state=FediFollower.ACCEPTED,
        )

        for peer in (BOB, DAVE):
            self.assert_read(lst, peer)

    def test_a_followers_list_is_404_unsigned_pending_stranger_and_server_actor(self):
        lst = self.lists[Visibility.FOLLOWERS]
        FediFollower.objects.create(
            actor=self.alice.fediactor,
            remote_actor_id=CAROL.actor_id,
            inbox=f"{CAROL.actor_id}/inbox",
            state=FediFollower.PENDING,
        )

        for peer in (None, CAROL, DAVE, SERVER):
            self.assert_not_found(lst.pk, peer)
        FediFollower.objects.filter(remote_actor_id=f"{BOB.actor_id}/").delete()
        self.assert_not_found(lst.pk, BOB)

    def test_a_private_list_is_404_to_everybody(self):
        lst = self.lists[Visibility.PRIVATE]

        for peer in (None, BOB, CAROL, SERVER):
            self.assert_not_found(lst.pk, peer)

    def test_a_signature_from_a_key_not_held_reads_as_unsigned(self):
        FediRemoteKey.objects.all().delete()
        public = reverse("list_detail", args=[self.lists[Visibility.PUBLIC].pk])

        signed, unsigned = self.get(public, BOB), self.get(public)

        self.assertEqual(signed.status_code, 200)
        self.assertEqual(signed.content, unsigned.content)
        self.assertEqual(signed["Cache-Control"], "public, max-age=60, stale-while-revalidate=60")
        self.assertEqual(unsigned["Cache-Control"], signed["Cache-Control"])
        self.assert_not_found(self.lists[Visibility.FOLLOWERS].pk, BOB)

    def test_a_blocked_account_signing_reads_nothing_and_is_not_cached(self):
        FediBlocking.objects.create(actor=self.alice.fediactor, remote_actor_id=CAROL.actor_id)

        for visibility in (Visibility.PUBLIC, Visibility.UNLISTED):
            for path in self.addresses(self.lists[visibility].pk):
                with self.subTest(path=path):
                    refused = self.get(path, CAROL)
                    self.assertEqual(refused.status_code, 404)
                    self.assertEqual(refused["Cache-Control"], "private, no-store")
                    self.assertIn("Signature", varies_on(refused))
                    self.assertEqual(self.get(path).status_code, 200)

    def test_a_suspended_server_signing_reads_nothing(self):
        block_domain(domain="other.example", severity=SUSPEND)

        for visibility in (Visibility.PUBLIC, Visibility.UNLISTED):
            self.assert_not_found(self.lists[visibility].pk, CAROL)
        self.assert_read(self.lists[Visibility.PUBLIC], BOB)

    def test_a_forged_claim_of_a_blocked_key_reads_as_unsigned(self):
        # Or anyone could learn whom she blocked by naming accounts until one is refused.
        FediBlocking.objects.create(actor=self.alice.fediactor, remote_actor_id=CAROL.actor_id)
        forged = {
            "HTTP_ACCEPT": AS2,
            "HTTP_SIGNATURE": (
                f'keyId="{CAROL.key_id}",headers="(request-target) host date",signature="AAAA"'
            ),
        }

        for path in self.addresses(self.lists[Visibility.PUBLIC].pk):
            with self.subTest(path=path):
                claimed, unsigned = self.client.get(path, **forged), self.get(path)
                self.assertEqual(claimed.status_code, 200)
                self.assertEqual(claimed.content, unsigned.content)
                self.assertEqual(claimed.get("Cache-Control"), unsigned.get("Cache-Control"))
                self.assertEqual(claimed["Vary"], unsigned["Vary"])

    def test_federation_off_answers_404(self):
        UserProfile.objects.filter(user=self.alice).update(fedi_enabled=False)

        for lst in self.lists.values():
            for peer in (None, BOB):
                self.assert_not_found(lst.pk, peer)

    @override_settings(ACTIVITYPUB_ENABLED=False)
    def test_activitypub_disabled_answers_404(self):
        for lst in self.lists.values():
            for peer in (None, BOB):
                self.assert_not_found(lst.pk, peer)

    def test_every_signed_read_of_a_list_address_costs_the_same_whatever_is_behind_it(self):
        missing = max(lst.pk for lst in self.lists.values()) + 1
        behind = [*(lst.pk for lst in self.lists.values()), missing]

        with override_settings(FEDI_SIGNED_GET_RATELIMIT=0):
            for list_id in behind:
                for path in self.addresses(list_id):
                    for peer in (BOB, CAROL):
                        with self.subTest(path=path, peer=peer.actor_id):
                            spent = self.get(path, peer)
                            self.assertEqual(spent.status_code, 429)
                            self.assertEqual(spent["Retry-After"], "60")

        cache.clear()
        public = reverse("list_detail", args=[self.lists[Visibility.PUBLIC].pk])
        with override_settings(FEDI_SIGNED_GET_RATELIMIT=1):
            for list_id in behind:
                for path in self.addresses(list_id):
                    self.get(path)
            self.assertEqual(self.get(public, BOB).status_code, 200)
            self.assertEqual(self.get(public, BOB).status_code, 429)

    def test_an_open_list_read_signed_stays_cacheable(self):
        for path in self.addresses(self.lists[Visibility.PUBLIC].pk):
            with self.subTest(path=path):
                answer = self.get(path, BOB)
                self.assertEqual(answer.status_code, 200)
                self.assertIn("Accept", varies_on(answer))
                self.assertIn("Signature", varies_on(answer))
                self.assertEqual(
                    answer["Cache-Control"], "public, max-age=60, stale-while-revalidate=60"
                )

    def test_a_followers_list_read_is_private_no_store_and_varies_on_signature(self):
        for path in self.addresses(self.lists[Visibility.FOLLOWERS].pk):
            with self.subTest(path=path):
                answer = self.get(path, BOB)
                self.assertEqual(answer.status_code, 200)
                self.assertEqual(answer["Cache-Control"], "private, no-store")
                self.assertIn("Signature", varies_on(answer))

    def test_the_page_varies_on_accept(self):
        path = reverse("list_detail", args=[self.lists[Visibility.PUBLIC].pk])

        page = self.client.get(path, HTTP_ACCEPT="text/html")
        document = self.get(path)

        self.assertEqual(page.status_code, 200)
        self.assertTrue(page["Content-Type"].startswith("text/html"))
        self.assertIn("Accept", varies_on(page))
        self.assertIn("Accept", varies_on(document))

    def test_the_document_is_always_the_reference_form_with_live_counts(self):
        lst = self.lists[Visibility.PUBLIC]
        path = reverse("list_detail", args=[lst.pk])
        items = absolute_url(reverse("list_items", args=[lst.pk]))

        shelf = self.get(path).json()

        self.assertIn("@context", shelf)
        self.assertEqual(shelf["href"], shelf["id"])
        self.assertEqual(shelf["attributedTo"], self.alice.fediactor.actor_id)
        self.assertEqual(shelf["totalItems"], 2)
        self.assertEqual((shelf["first"], shelf["last"]), (f"{items}?page=1", f"{items}?page=1"))
        self.assertNotIn("orderedItems", shelf)

        entry_add(lst=lst, work=Movie.objects.create(tmdb_id=128, title="Mononoke"), by=self.alice)
        lst.refresh_from_db()
        shelf = self.get(path).json()

        self.assertEqual(shelf["totalItems"], 3)
        self.assertEqual(shelf["updated"], ap_time(lst.updated_at))
        self.assertNotIn("orderedItems", shelf)

    def many(self, count):
        """Return a public list of ``count`` titles, their order not the order they were added."""
        lst = List.objects.create(owner=self.alice, title="Many", visibility=Visibility.PUBLIC)
        films = Movie.objects.bulk_create(
            Movie(tmdb_id=10_000 + n, title=f"Film {n}") for n in range(count - 1)
        )
        ListEntry.objects.bulk_create(
            ListEntry(
                list=lst,
                movie=film,
                position=count - n,
                note=f" Note {n}\r\nsecond line " if n % 2 else "",
            )
            for n, film in enumerate(films)
        )
        ListEntry.objects.create(list=lst, show=self.series, position=count - 1)
        return lst

    def test_the_items_collection_names_its_first_and_last_page(self):
        empty = List.objects.create(owner=self.alice, title="Empty", visibility="public")
        for lst, last in ((self.many(250), 3), (empty, 1)):
            items = absolute_url(reverse("list_items", args=[lst.pk]))
            with self.subTest(titles=lst.entries.count()):
                collection = self.get(reverse("list_items", args=[lst.pk])).json()

                self.assertEqual(collection["id"], items)
                self.assertEqual(collection["type"], "OrderedCollection")
                self.assertEqual(collection["totalItems"], lst.entries.count())
                self.assertEqual(collection["first"], f"{items}?page=1")
                self.assertEqual(collection["last"], f"{items}?page={last}")
                self.assertNotIn("orderedItems", collection)

    def test_items_pages_hold_100_in_list_order_with_prev_and_next(self):
        lst = self.many(250)
        items = absolute_url(reverse("list_items", args=[lst.pk]))
        in_order = [
            (
                absolute_url(
                    reverse("movie_details", args=[entry.movie_id])
                    if entry.movie_id
                    else reverse("tv_show", args=[entry.show_id])
                ),
                entry.note.replace("\r\n", "\n").strip(),
            )
            for entry in lst.entries.order_by("position", "pk")
        ]
        read = []
        for page, prev, following in ((1, None, 2), (2, 1, 3), (3, 2, None)):
            with self.subTest(page=page):
                doc = self.get(f"{reverse('list_items', args=[lst.pk])}?page={page}").json()

                self.assertEqual(doc["id"], f"{items}?page={page}")
                self.assertEqual(doc["type"], "OrderedCollectionPage")
                self.assertEqual(doc["partOf"], items)
                self.assertEqual(len(doc["orderedItems"]), 100 if page < 3 else 50)
                self.assertEqual(doc.get("prev"), prev and f"{items}?page={prev}")
                self.assertEqual(doc.get("next"), following and f"{items}?page={following}")
                read += [(i["withRegardTo"], i.get("commentText", "")) for i in doc["orderedItems"]]

        self.assertEqual(read, in_order)
        self.assertIn((absolute_url(reverse("tv_show", args=[self.series.pk])), ""), read)

    def test_a_page_past_the_end_is_empty_and_a_page_below_one_is_404(self):
        items = reverse("list_items", args=[self.lists[Visibility.PUBLIC].pk])

        past = self.get(f"{items}?page=4")

        self.assertEqual(past.status_code, 200)
        self.assertEqual(past.json()["orderedItems"], [])
        self.assertNotIn("prev", past.json())
        self.assertNotIn("next", past.json())
        for asked in ("0", "-1", "two", "", str(2**63 - 1), "9" * 30):
            with self.subTest(page=asked):
                self.assertEqual(self.get(f"{items}?page={asked}").status_code, 404)

    def test_the_items_address_answers_without_a_slash_redirect(self):
        items = reverse("list_items", args=[self.lists[Visibility.PUBLIC].pk])

        self.assertFalse(items.endswith("/"))
        for path in (items, f"{items}?page=1"):
            with self.subTest(path=path):
                self.assertEqual(self.get(path).status_code, 200)
                self.assertEqual(self.get(path, SERVER).status_code, 200)

    def test_a_browser_asking_for_the_items_is_sent_to_the_page_whatever_the_number_holds(self):
        missing = max(lst.pk for lst in self.lists.values()) + 1

        for list_id in (
            self.lists[Visibility.PUBLIC].pk,
            self.lists[Visibility.PRIVATE].pk,
            missing,
        ):
            with self.subTest(list_id=list_id):
                answer = self.client.get(reverse("list_items", args=[list_id]))

                self.assertRedirects(
                    answer, reverse("list_detail", args=[list_id]), fetch_redirect_response=False
                )
                self.assertIn("Accept", varies_on(answer))

    def test_a_deleted_list_is_404(self):
        lst = self.lists[Visibility.PUBLIC]
        list_id = lst.pk
        self.assert_read(lst)

        list_delete(lst=lst)

        self.assert_not_found(list_id)
        self.assert_not_found(list_id, BOB)
