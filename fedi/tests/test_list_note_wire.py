"""The post a list is published in, byte for byte.

A list travels as an ordinary Note carrying NeoDB's ``Shelf`` among its pieces.
What Mastodon shows is the Note's text, and it must not change when only the
titles do, or every addition would read there as an edit; what NeoDB keeps is
the envelope. Both have to fit one inbox body, measured as it is sent.
"""

import json
from collections.abc import Sequence
from datetime import UTC, datetime
from unittest.mock import Mock, patch
from uuid import UUID

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse

from fedi.audience import AS_PUBLIC
from fedi.models import FediActivity
from fedi.services.list_notes import (
    CREATE,
    INLINE_BUDGET_BYTES,
    UPDATE,
    WIDEST_TOTAL,
    ListedWork,
    ListHeader,
    items_collection,
    items_page,
    list_activity,
    list_content,
    list_document,
    write_list_note,
)
from fedi.services.movies import movie_ap_object
from fedi.services.tv import tv_ap_object
from fedi.tests.test_wire_context import AS2_TERMS
from fedi.utils import AP_CONTEXT, absolute_url, post_activity, wire_body
from movies.models import Movie
from tv.models import TvShow

CREATED = datetime(2026, 10, 17, 18, 2, 11, 123456, tzinfo=UTC)
UPDATED = datetime(2026, 11, 1, 19, 24, 17, 654321, tzinfo=UTC)
NOTE_UUID = UUID("11111111-1111-4111-8111-111111111111")
ACTIVITY_UUID = UUID("22222222-2222-4222-8222-222222222222")
LATER_ACTIVITY_UUID = UUID("33333333-3333-4333-8333-333333333333")
NEW_NOTE_UUID = UUID("44444444-4444-4444-8444-444444444444")
ACTOR = "https://example.com/users/alice"
FOLLOWERS = "https://example.com/users/alice/followers"
LIST_URL = "https://example.com/lists/12/"
ITEMS_URL = "https://example.com/lists/12/items"
FILM = ListedWork(url="https://example.com/movies/details/603/", note="")
SERIES = ListedWork(url="https://example.com/tv/show/42/", note="Season one only.")
EMOJI = "\U0001f3ac"

# The terms a list's post uses that ActivityStreams 2.0 defines, beyond a note's.
LIST_AS2_TERMS = AS2_TERMS | {
    "name",
    "mediaType",
    "href",
    "totalItems",
    "orderedItems",
    "first",
    "last",
}


def a_header(**changes) -> ListHeader:
    fields = {
        "url": LIST_URL,
        "items_url": ITEMS_URL,
        "title": "Films for a rainy Sunday",
        "description": "Slow ones.\nLong ones.",
        "visibility": "public",
        "created_at": CREATED,
        "updated_at": UPDATED,
    }
    return ListHeader(**{**fields, **changes})


def for_followers(**changes) -> ListHeader:
    """A list that goes inline, as only a followers-only one does."""
    return a_header(visibility="followers", **changes)


def an_activity(header=None, works=(), verb=CREATE) -> dict:
    return list_activity(
        header or a_header(),
        verb=verb,
        author=ACTOR,
        followers_url=FOLLOWERS,
        note_uuid=NOTE_UUID,
        activity_id=f"https://example.com/activities/{ACTIVITY_UUID}",
        works=works,
    )


def shelf_of(activity: dict) -> dict:
    return activity["object"]["relatedWith"][0]


class Countless(Sequence):
    """As many titles as a list could ever declare, none of which can be read."""

    def __len__(self):
        return WIDEST_TOTAL

    def __getitem__(self, index):
        raise AssertionError("a list this long is never written out")


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class AListNoteOnTheWireTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = get_user_model().objects.create_user(username="alice", password="pwd")

    def write(self, header=None, works=(), *, activity=None, note_uuid=None, ids=(), announce=True):
        ids = list(ids) or [NOTE_UUID, ACTIVITY_UUID]
        with (
            patch("fedi.services.list_notes.uuid4", side_effect=ids),
            patch("fedi.services.list_notes.enqueue_fanout"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            return write_list_note(
                owner=self.user,
                header=header or a_header(),
                works=list(works),
                activity=activity,
                note_uuid=note_uuid,
                announce=announce,
            )

    def test_a_public_list_note_is_written_exactly(self):
        act, note_uuid = self.write(works=[FILM, SERIES])

        note = f"https://example.com/notes/{NOTE_UUID}"
        expected = {
            "@context": AP_CONTEXT,
            "id": f"https://example.com/activities/{ACTIVITY_UUID}",
            "type": "Create",
            "actor": ACTOR,
            "to": [AS_PUBLIC],
            "cc": [FOLLOWERS],
            "object": {
                "id": note,
                "type": "Note",
                "attributedTo": ACTOR,
                "url": note,
                "to": [AS_PUBLIC],
                "cc": [FOLLOWERS],
                "content": (
                    "<p><strong>Films for a rainy Sunday</strong></p>"
                    "<p>Slow ones.<br>Long ones.</p>"
                    f'<p><a href="{LIST_URL}">{LIST_URL}</a></p>'
                ),
                "published": "2026-10-17T18:02:11.123456+00:00",
                "likes": {"id": f"{note}/likes", "type": "Collection"},
                "shares": {"id": f"{note}/shares", "type": "Collection"},
                "replies": {"id": f"{note}/replies", "type": "Collection"},
                "relatedWith": [
                    {
                        "id": LIST_URL,
                        "type": "Shelf",
                        "name": "Films for a rainy Sunday",
                        "content": "Slow ones.\nLong ones.",
                        "mediaType": "text/plain",
                        "published": "2026-10-17T18:02:11.123456+00:00",
                        "updated": "2026-11-01T19:24:17.654321+00:00",
                        "attributedTo": ACTOR,
                        "href": LIST_URL,
                        "totalItems": 2,
                        "first": f"{ITEMS_URL}?page=1",
                        "last": f"{ITEMS_URL}?page=1",
                    }
                ],
            },
            "published": "2026-10-17T18:02:11.123456+00:00",
        }
        # The bytes, key order included: what is sent is a function of the list.
        self.assertEqual(wire_body(act.payload), wire_body(expected))
        self.assertEqual(note_uuid, NOTE_UUID)
        stored = FediActivity.objects.get(pk=act.pk)
        self.assertEqual(stored.payload, expected)
        self.assertEqual(
            (stored.type, stored.visibility, stored.action), ("Create", "public", "list")
        )
        self.assertEqual(stored.created_at, CREATED)

    def test_each_visibility_is_addressed_as_mastodon_writes_it(self):
        cases = {
            "public": ([AS_PUBLIC], [FOLLOWERS]),
            "unlisted": ([FOLLOWERS], [AS_PUBLIC]),
            "followers": ([FOLLOWERS], []),
            "direct": ([], []),
        }
        for visibility, (to, cc) in cases.items():
            with self.subTest(visibility):
                activity = an_activity(a_header(visibility=visibility), [FILM])

                for part in (activity, activity["object"]):
                    self.assertEqual((part["to"], part["cc"]), (to, cc))

    def test_content_is_the_title_the_description_and_the_link(self):
        self.assertEqual(
            list_content(a_header()),
            "<p><strong>Films for a rainy Sunday</strong></p>"
            "<p>Slow ones.<br>Long ones.</p>"
            f'<p><a href="{LIST_URL}">{LIST_URL}</a></p>',
        )

    def test_content_escapes_markup_and_breaks_lines_and_paragraphs(self):
        header = a_header(
            title='<b>Tom & "Jerry"</b>', description="One\nline\n\n\nTwo <i>it's</i>"
        )

        self.assertEqual(
            list_content(header),
            "<p><strong>&lt;b&gt;Tom &amp; &quot;Jerry&quot;&lt;/b&gt;</strong></p>"
            "<p>One<br>line</p>"
            "<p>Two &lt;i&gt;it&#x27;s&lt;/i&gt;</p>"
            f'<p><a href="{LIST_URL}">{LIST_URL}</a></p>',
        )

    def test_content_is_byte_identical_when_only_the_titles_change(self):
        texts = {
            an_activity(header, works)["object"]["content"]
            for header in (a_header(), for_followers())
            for works in ([], [FILM], [SERIES, FILM], [FILM] * 600)
        }

        self.assertEqual(len(texts), 1)

    def test_whether_content_carries_the_description_depends_on_title_and_description_alone(self):
        def described(header, count, verb):
            content = an_activity(header, [FILM] * count, verb)["object"]["content"]
            return content == list_content(header, described=True)

        # The lightest emoji description the widest list leaves out of the text:
        # the one where a decision taken on the titles at hand would differ.
        low, high = 1, 2000
        while low < high:
            middle = (low + high) // 2
            if described(a_header(description=EMOJI * middle), 10**6, UPDATE):
                low = middle + 1
            else:
                high = middle
        cases = {
            "light": (a_header(), True),
            "on the edge": (a_header(description=EMOJI * low), False),
            "heavy": (a_header(description=EMOJI * 2000), False),
        }
        for name, (header, expected) in cases.items():
            for count in (0, 99, 100, 10**6):
                for verb in (CREATE, UPDATE):
                    with self.subTest(name, titles=count, verb=verb):
                        self.assertIs(described(header, count, verb), expected)

    def test_an_empty_description_leaves_no_empty_paragraph(self):
        self.assertEqual(
            list_content(a_header(description="")),
            "<p><strong>Films for a rainy Sunday</strong></p>"
            f'<p><a href="{LIST_URL}">{LIST_URL}</a></p>',
        )

    def test_a_renaming_update_carries_updated_on_the_note_the_envelope_and_the_activity(self):
        first, note_uuid = self.write(works=[FILM])
        later = a_header(title="Renamed", updated_at=datetime(2026, 11, 2, 8, 0, 0, 1, tzinfo=UTC))

        act, kept = self.write(
            later, [FILM], activity=first, note_uuid=note_uuid, ids=[LATER_ACTIVITY_UUID]
        )

        self.assertEqual((act.pk, kept), (first.pk, NOTE_UUID))
        self.assertEqual(act.type, "Update")
        self.assertEqual(act.ap_id, f"https://example.com/activities/{LATER_ACTIVITY_UUID}")
        stamp = "2026-11-02T08:00:00.000001+00:00"
        payload = act.payload
        self.assertEqual(payload["updated"], stamp)
        self.assertEqual(payload["object"]["updated"], stamp)
        self.assertEqual(shelf_of(payload)["updated"], stamp)
        self.assertEqual(payload["published"], "2026-10-17T18:02:11.123456+00:00")
        self.assertEqual(payload["object"]["id"], f"https://example.com/notes/{NOTE_UUID}")

    def test_a_change_of_titles_alone_is_no_edit_of_the_note(self):
        first, note_uuid = self.write(works=[FILM])
        later = a_header(updated_at=datetime(2026, 11, 2, 8, 0, 0, 1, tzinfo=UTC))

        act, _ = self.write(
            later, [SERIES, FILM], activity=first, note_uuid=note_uuid, ids=[LATER_ACTIVITY_UUID]
        )

        self.assertEqual(act.type, "Update")
        self.assertNotIn("updated", act.payload)
        self.assertNotIn("updated", act.payload["object"])
        self.assertEqual(shelf_of(act.payload)["updated"], "2026-11-02T08:00:00.000001+00:00")

    def test_the_note_keeps_the_date_of_its_last_edit_while_only_the_titles_change(self):
        first, note_uuid = self.write(works=[FILM])
        renamed = a_header(title="Renamed", updated_at=datetime(2026, 11, 2, 8, 0, tzinfo=UTC))
        edited, _ = self.write(
            renamed, [FILM], activity=first, note_uuid=note_uuid, ids=[ACTIVITY_UUID]
        )
        later = a_header(title="Renamed", updated_at=datetime(2026, 11, 3, 8, 0, tzinfo=UTC))

        act, _ = self.write(
            later, [SERIES], activity=edited, note_uuid=note_uuid, ids=[LATER_ACTIVITY_UUID]
        )

        stamp = "2026-11-02T08:00:00.000000+00:00"
        self.assertEqual((act.payload["updated"], act.payload["object"]["updated"]), (stamp,) * 2)
        self.assertEqual(shelf_of(act.payload)["updated"], "2026-11-03T08:00:00.000000+00:00")

    def test_a_create_carries_no_updated_on_the_note(self):
        act, _ = self.write(works=[FILM])

        self.assertNotIn("updated", act.payload)
        self.assertNotIn("updated", act.payload["object"])
        self.assertEqual(shelf_of(act.payload)["updated"], "2026-11-01T19:24:17.654321+00:00")

    def test_every_date_is_written_to_the_microsecond(self):
        round_second = datetime(2026, 10, 17, 18, 2, 11, tzinfo=UTC)
        activity = an_activity(
            a_header(created_at=round_second, updated_at=round_second), verb=UPDATE
        )

        stamp = "2026-10-17T18:02:11.000000+00:00"
        for part in (activity, activity["object"], shelf_of(activity)):
            self.assertEqual((part["published"], part["updated"]), (stamp, stamp))

    def test_the_envelope_is_attributed_dated_and_typed_as_a_collection(self):
        shelf = shelf_of(an_activity(works=[FILM]))

        self.assertEqual(shelf["type"], "Shelf")
        self.assertNotIn("shelfType", shelf)
        self.assertEqual((shelf["id"], shelf["href"]), (LIST_URL, LIST_URL))
        self.assertEqual(shelf["attributedTo"], ACTOR)
        self.assertEqual(shelf["name"], "Films for a rainy Sunday")
        self.assertEqual(shelf["content"], "Slow ones.\nLong ones.")
        self.assertEqual(shelf["mediaType"], "text/plain")
        self.assertEqual(shelf["published"], "2026-10-17T18:02:11.123456+00:00")
        self.assertEqual(shelf["updated"], "2026-11-01T19:24:17.654321+00:00")
        self.assertNotIn("to", shelf)
        self.assertNotIn("@context", shelf)

    def test_items_follow_the_list_order_and_carry_comment_text_only_when_written(self):
        works = [SERIES, FILM, ListedWork(url="https://example.com/movies/details/7/", note="Yes.")]

        self.assertEqual(
            shelf_of(an_activity(for_followers(), works))["orderedItems"],
            [
                {
                    "type": "ShelfItem",
                    "withRegardTo": SERIES.url,
                    "commentText": "Season one only.",
                },
                {"type": "ShelfItem", "withRegardTo": FILM.url},
                {
                    "type": "ShelfItem",
                    "withRegardTo": "https://example.com/movies/details/7/",
                    "commentText": "Yes.",
                },
            ],
        )

    def test_withregardto_is_the_id_the_catalogue_document_serves_for_films_and_series(self):
        movie = Movie.objects.create(tmdb_id=603, title="The Matrix")
        show = TvShow.objects.create(tmdb_id=1396, title="Breaking Bad")
        # Spelled as the lists app spells a title it hands over: by row id, no join.
        works = [
            ListedWork(url=absolute_url(reverse("movie_details", args=[movie.id])), note=""),
            ListedWork(url=absolute_url(reverse("tv_show", args=[show.id])), note=""),
        ]

        items = shelf_of(an_activity(for_followers(), works))["orderedItems"]

        self.assertEqual(
            [item["withRegardTo"] for item in items],
            [movie_ap_object(movie)["id"], tv_ap_object(show, "show")["id"]],
        )

    def test_a_followers_only_list_under_the_budget_travels_inline_without_first(self):
        shelf = shelf_of(an_activity(for_followers(), [FILM, SERIES]))

        self.assertEqual(len(shelf["orderedItems"]), 2)
        self.assertNotIn("first", shelf)
        self.assertNotIn("last", shelf)

    def test_a_public_or_unlisted_list_travels_by_reference_whatever_its_size(self):
        for visibility in ("public", "unlisted"):
            for works in ([], [FILM], [FILM, SERIES] * 150):
                with self.subTest(visibility, titles=len(works)):
                    shelf = shelf_of(an_activity(a_header(visibility=visibility), works))

                    self.assertNotIn("orderedItems", shelf)
                    self.assertEqual(shelf["totalItems"], len(works))
                    self.assertEqual(shelf["first"], f"{ITEMS_URL}?page=1")
                    self.assertEqual(shelf["last"], f"{ITEMS_URL}?page={max(1, len(works) // 100)}")

    def test_a_followers_only_list_over_the_budget_travels_by_reference(self):
        activity = an_activity(for_followers(), [FILM] * 600)
        shelf = shelf_of(activity)

        self.assertNotIn("orderedItems", shelf)
        self.assertEqual(shelf["totalItems"], 600)
        self.assertEqual(shelf["first"], f"{ITEMS_URL}?page=1")
        self.assertEqual(shelf["last"], f"{ITEMS_URL}?page=6")
        self.assertLessEqual(len(wire_body(activity)), INLINE_BUDGET_BYTES)

    def test_the_budget_is_measured_on_the_bytes_post_activity_sends(self):
        works = [FILM] * 10
        header = for_followers()
        base = len(
            wire_body(an_activity(header, [*works[:-1], ListedWork(url=FILM.url, note="x")]))
        )
        # A note that brings the inline activity exactly to the budget, then a byte past it.
        exact = ListedWork(url=FILM.url, note="x" * (1 + INLINE_BUDGET_BYTES - base))
        over = ListedWork(url=FILM.url, note=exact.note + "x")

        at_budget = an_activity(header, [*works[:-1], exact])
        past_it = an_activity(header, [*works[:-1], over])

        self.assertEqual(len(wire_body(at_budget)), INLINE_BUDGET_BYTES)
        self.assertIn("orderedItems", shelf_of(at_budget))
        self.assertNotIn("orderedItems", shelf_of(past_it))
        sent = []
        with (
            patch("fedi.utils.build_signed_headers", return_value=({}, None)),
            patch(
                "fedi.utils._dialled_post",
                side_effect=lambda url, body, headers: sent.append(body) or Mock(status_code=202),
            ),
            self.assertLogs("fedi.http", "INFO"),
        ):
            post_activity(self.user.fediactor, "https://peer.example/inbox", at_budget)
        self.assertEqual(sent, [wire_body(at_budget)])

    def test_the_same_list_always_makes_the_same_choice(self):
        header = for_followers()
        for works in ([FILM], [FILM] * 300, [FILM] * 600):
            with self.subTest(titles=len(works)):
                first = an_activity(header, works)

                self.assertEqual(wire_body(an_activity(header, works)), wire_body(first))
                updated = an_activity(header, works, UPDATE)
                self.assertEqual(
                    "orderedItems" in shelf_of(updated), "orderedItems" in shelf_of(first)
                )
                self.assertEqual(updated["object"]["content"], first["object"]["content"])

    def test_a_description_too_heavy_for_the_budget_leaves_content_and_stays_in_the_envelope(self):
        heavy = EMOJI * 2000
        activity = an_activity(a_header(description=heavy), [FILM])

        self.assertEqual(
            activity["object"]["content"],
            "<p><strong>Films for a rainy Sunday</strong></p>"
            f'<p><a href="{LIST_URL}">{LIST_URL}</a></p>',
        )
        self.assertEqual(shelf_of(activity)["content"], heavy)

    def test_the_heaviest_possible_list_still_fits_the_budget(self):
        header = a_header(title=EMOJI * 255, description=EMOJI * 2000)

        activity = an_activity(header, Countless(), UPDATE)

        self.assertEqual(shelf_of(activity)["totalItems"], WIDEST_TOTAL)
        self.assertLessEqual(len(wire_body(activity)), INLINE_BUDGET_BYTES)

    def test_an_empty_followers_only_list_travels_as_an_empty_ordered_items(self):
        shelf = shelf_of(an_activity(for_followers(), []))

        self.assertEqual(shelf["totalItems"], 0)
        self.assertEqual(shelf["orderedItems"], [])
        self.assertNotIn("first", shelf)

    def test_the_note_carries_no_tag_and_no_attachment(self):
        for works in ([FILM], [FILM] * 600):
            note = an_activity(works=works)["object"]

            for field in ("tag", "attachment", "summary", "sensitive"):
                self.assertNotIn(field, note)

    def test_a_list_note_declares_every_term_and_type_it_uses(self):
        activity = an_activity(for_followers(), [SERIES], UPDATE)
        by_reference = shelf_of(an_activity(works=[FILM] * 600))
        context = next(part for part in activity["@context"] if isinstance(part, dict))
        note = activity["object"]
        shelf = shelf_of(activity)

        used = set(note) | set(shelf) | set(by_reference) | set(shelf["orderedItems"][0])
        self.assertEqual(used - LIST_AS2_TERMS - set(context), set())
        for invented in ("relatedWith", "withRegardTo", "commentText", "Shelf", "ShelfItem"):
            self.assertIn(invented, context)

    def test_a_post_for_another_audience_is_withdrawn_and_written_anew_at_a_new_address(self):
        first, note_uuid = self.write(works=[FILM])

        with patch("fedi.services.notes.enqueue_fanout"):
            act, moved = self.write(
                a_header(visibility="followers"),
                [FILM],
                activity=first,
                note_uuid=note_uuid,
                ids=[NEW_NOTE_UUID, LATER_ACTIVITY_UUID],
            )

        first.refresh_from_db()
        self.assertEqual(first.type, "Delete")
        self.assertEqual(first.payload["object"], f"https://example.com/notes/{NOTE_UUID}")
        self.assertNotEqual(act.pk, first.pk)
        self.assertEqual((act.type, act.visibility, moved), ("Create", "followers", NEW_NOTE_UUID))
        self.assertEqual(act.payload["object"]["id"], f"https://example.com/notes/{NEW_NOTE_UUID}")

    def test_an_edit_of_a_record_is_news_only_when_announced(self):
        record, note_uuid = self.write(works=[FILM])
        FediActivity.objects.filter(pk=record.pk).update(backfilled=True)
        record.refresh_from_db()
        renamed = a_header(title="Renamed")

        silent, _ = self.write(
            renamed,
            [FILM],
            activity=record,
            note_uuid=note_uuid,
            ids=[ACTIVITY_UUID],
            announce=False,
        )
        self.assertTrue(FediActivity.objects.get(pk=silent.pk).backfilled)
        news, _ = self.write(
            renamed, [FILM], activity=silent, note_uuid=note_uuid, ids=[LATER_ACTIVITY_UUID]
        )
        self.assertFalse(FediActivity.objects.get(pk=news.pk).backfilled)

    def test_the_post_is_sent_on_commit_unless_federation_is_off(self):
        for enabled in (True, False):
            with self.subTest(fedi_enabled=enabled):
                profile = self.user.userprofile
                profile.fedi_enabled = enabled
                profile.save(update_fields=["fedi_enabled"])
                with (
                    patch("fedi.services.list_notes.enqueue_fanout") as fanned,
                    self.captureOnCommitCallbacks(execute=True),
                ):
                    act, _ = write_list_note(
                        owner=self.user,
                        header=a_header(),
                        works=[FILM],
                        activity=None,
                        note_uuid=None,
                        announce=True,
                    )

                if enabled:
                    fanned.assert_called_once_with(act)
                else:
                    fanned.assert_not_called()


class TheListAddressAndItsPagesTests(TestCase):
    def test_the_list_address_answers_the_envelope_by_reference(self):
        document = list_document(a_header(), author=ACTOR, total=250)

        self.assertEqual(document["@context"], AP_CONTEXT)
        self.assertEqual(document["type"], "Shelf")
        self.assertEqual(
            (document["first"], document["last"]), (f"{ITEMS_URL}?page=1", f"{ITEMS_URL}?page=3")
        )
        self.assertNotIn("orderedItems", document)

    def test_the_titles_pages_link_only_to_pages_that_exist(self):
        header = a_header()

        self.assertEqual(items_collection(header, total=0)["last"], f"{ITEMS_URL}?page=1")
        cases = {1: (None, 2), 2: (1, 3), 3: (2, None), 4: (None, None)}
        for page, (prev, following) in cases.items():
            with self.subTest(page=page):
                doc = items_page(header, total=250, page=page, works=[FILM] if page < 4 else [])

                self.assertEqual(doc["partOf"], ITEMS_URL)
                self.assertEqual(doc.get("prev"), prev and f"{ITEMS_URL}?page={prev}")
                self.assertEqual(doc.get("next"), following and f"{ITEMS_URL}?page={following}")
        self.assertEqual(
            json.loads(wire_body(items_page(header, total=250, page=4, works=[])))["orderedItems"],
            [],
        )
