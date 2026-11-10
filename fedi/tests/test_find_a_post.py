"""Which addresses name a post this server can open, and which name nothing.

Somebody holding a link asks to read it here by pasting it. Ours answers at the
address itself; a peer's answers at the page minted for it when the post
arrived. Nothing is dereferenced — a post that never reached this server has no
page here.

What is pasted is rarely what was minted, either: an address comes back from a
browser's bar with a slash on the end, from a share sheet with words added to
count the sharing, from a page with the fragment it was scrolled to. All of
those name the same post, and all of them defeat an exact match, so the ones
below are the spellings a reader actually arrives with.
"""

import uuid

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from fedi.models import FediActivity, FediRemoteActivity, FediRemoteActor
from fedi.selectors import post_page_for
from fedi.utils_actor import ensure_activitypub_identity
from fedi.utils_remote import address_spellings

HERE = "https://example.com"
PEER = "peer.example"


@override_settings(ACTIVITYPUB_DOMAIN=HERE, ACTIVITYPUB_ENABLED=True)
class FindAPostByItsLinkTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        user = get_user_model().objects.create_user("alice", password="pass-for-tests")
        ensure_activitypub_identity(user, expose=True)
        cls.actor = user.fediactor
        cls.peer = FediRemoteActor.objects.create(
            id=f"https://{PEER}/users/bob", username="bob", host=PEER, is_moviebuff=True
        )

    def ours(self, *, deleted=False, obj=None):
        note_id = f"{HERE}/notes/{uuid.uuid4()}"
        activity_id = f"{HERE}/activities/{uuid.uuid4()}"
        published = FediActivity.objects.create(
            actor=self.actor,
            ap_id=activity_id,
            type="Create",
            payload={"id": activity_id, "type": "Create", "object": obj or {"id": note_id}},
        )
        if deleted:
            FediActivity.objects.filter(pk=published.pk).update(deleted_at=timezone.now())
        return note_id, activity_id

    def theirs(self, *, url=""):
        note_id = f"https://{PEER}/notes/{uuid.uuid4()}"
        obj = {"id": note_id, "type": "Note", "content": "hello"}
        if url:
            obj["url"] = url
        return FediRemoteActivity.objects.create(
            remote_actor=self.peer,
            ap_id=f"https://{PEER}/act/{uuid.uuid4()}",
            type="Create",
            payload={"type": "Create", "actor": self.peer.id, "object": obj},
        )

    def test_our_own_note_opens_at_its_own_address(self):
        note_id, _ = self.ours()
        self.assertEqual(
            post_page_for(note_id, reader=None), f"/notes/{note_id.rsplit('/', 1)[-1]}"
        )

    def test_the_activity_that_published_a_note_opens_the_note(self):
        note_id, activity_id = self.ours()
        self.assertEqual(
            post_page_for(activity_id, reader=None), f"/notes/{note_id.rsplit('/', 1)[-1]}"
        )

    def test_a_note_taken_back_opens_nothing(self):
        note_id, activity_id = self.ours(deleted=True)
        self.assertIsNone(post_page_for(note_id, reader=None))
        self.assertIsNone(post_page_for(activity_id, reader=None))

    def test_an_activity_carrying_no_note_of_ours_is_not_a_post(self):
        # A Like names somebody else's note; opening it here would open theirs.
        activity_id = f"{HERE}/activities/{uuid.uuid4()}"
        FediActivity.objects.create(
            actor=self.actor,
            ap_id=activity_id,
            type="Like",
            payload={"id": activity_id, "type": "Like", "object": f"https://{PEER}/notes/7"},
        )
        self.assertIsNone(post_page_for(activity_id, reader=None))

    def test_a_peers_post_opens_at_the_page_minted_for_it(self):
        row = self.theirs()
        self.assertEqual(
            post_page_for(row.object_id, reader=None), reverse("remote_note", args=[row.id])
        )
        self.assertEqual(
            post_page_for(row.ap_id, reader=None), reverse("remote_note", args=[row.id])
        )

    def test_a_peers_post_is_found_by_the_address_its_reader_would_copy(self):
        # Most servers give a note one id and another address for people, and
        # the second is the one in a reader's clipboard.
        row = self.theirs(url=f"https://{PEER}/@bob/109")
        self.assertEqual(
            post_page_for(f"https://{PEER}/@bob/109", reader=None),
            reverse("remote_note", args=[row.id]),
        )

    def test_our_own_post_opens_however_its_address_was_copied(self):
        note_id, _ = self.ours()
        name = note_id.rsplit("/", 1)[-1]
        page = f"/notes/{name}"
        spellings = {
            "a browser's bar": f"{note_id}/",
            "a share sheet": f"{note_id}?utm_source=share",
            "a place on a page": f"{note_id}#liked",
            "typed by hand": note_id.removeprefix("https://"),
            "a server linked under www": note_id.replace("https://", "https://www."),
            "pasted with the spaces around it": f"  {note_id}  ",
            "copied as the eye reads it": note_id.replace(name, name.upper()),
        }
        for whence, spelling in spellings.items():
            self.assertEqual(post_page_for(spelling, reader=None), page, whence)

    def test_a_peers_post_opens_however_its_address_was_copied(self):
        row = self.theirs(url=f"https://{PEER}/@bob/109")
        page = reverse("remote_note", args=[row.id])
        for spelling in (
            f"{row.object_id}/",
            f"{row.object_id}?ref=share",
            f"https://{PEER}/@bob/109/",
            f"https://{PEER}/@bob/109#comment",
        ):
            self.assertEqual(post_page_for(spelling, reader=None), page, spelling)

    def test_a_post_that_never_reached_this_server_has_no_page(self):
        self.assertIsNone(post_page_for(f"https://{PEER}/notes/{uuid.uuid4()}", reader=None))

    def test_an_address_here_that_names_no_post_opens_nothing(self):
        self.assertIsNone(post_page_for(f"{HERE}/movies/details/1/", reader=None))

    def test_something_that_is_not_a_web_address_is_not_looked_up(self):
        for query in ("", "  ", "Fight Club", "ftp://peer.example/notes/1", "@bob@peer.example"):
            self.assertIsNone(post_page_for(query, reader=None), query)


@override_settings(ACTIVITYPUB_DOMAIN=HERE, ACTIVITYPUB_ENABLED=False)
class FederationOffTests(SimpleTestCase):
    def test_no_post_has_a_page_where_federation_is_off(self):
        # The two pages that would answer are not served, so naming one would
        # send the reader to a 404 dressed as an answer.
        self.assertIsNone(post_page_for(f"{HERE}/notes/{uuid.uuid4()}", reader=None))
        self.assertIsNone(post_page_for(f"https://{PEER}/notes/{uuid.uuid4()}", reader=None))


class HowAnAddressIsSpelledTests(SimpleTestCase):
    """The spellings one pasted address is looked for under."""

    def test_the_address_as_it_was_pasted_comes_first(self):
        # Whatever else is tried, the exact thing somebody handed over is tried
        # before anything tidied up on their behalf.
        spellings = address_spellings("https://peer.example/notes/7?ref=share#top")

        self.assertEqual(spellings[0], "https://peer.example/notes/7?ref=share")
        self.assertIn("https://peer.example/notes/7", spellings)

    def test_the_fragment_never_survives(self):
        # It names a place inside a page, never a page.
        for spelling in address_spellings("https://peer.example/notes/7#liked"):
            self.assertNotIn("#", spelling)

    def test_a_host_and_a_path_are_an_address_even_with_nothing_in_front(self):
        self.assertEqual(
            address_spellings("peer.example/notes/7")[0], "https://peer.example/notes/7"
        )

    def test_words_are_not_an_address(self):
        for query in ("", "   ", "Fight Club", "@bob@peer.example", "ftp://peer.example/notes/7"):
            self.assertEqual(address_spellings(query), [], query)
