"""A stranger's markup is parsed while a page is drawn, so only so much of it is parsed.

bleach takes quadratic time over repeated tags, and a note stores in no time at
all: the cost lands on whoever opens the feed, in a web worker, on every view.
"""

from html.parser import HTMLParser
from unittest.mock import patch

import bleach
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils.html import strip_tags

from fedi.models import FediActivity
from fedi.services.movies import MAX_REVIEW_CHARS, review_of
from fedi.services.pieces import MARK_PIECES_MAX, mark_in, markup_stripped
from fedi.services.remote_lists import DESCRIPTION_MAX, _description
from fedi.services.remote_sync import actor_defaults, sync_remote_actor
from fedi.services.replies import ingest_reply
from fedi.utils import REMOTE_ALLOWED_ATTRS, REMOTE_ALLOWED_TAGS, sanitize_remote_html
from fedi.utils_remote import (
    PEER_MARKUP_MAX_AMPERSANDS,
    PEER_MARKUP_MAX_CHARS,
    PEER_MARKUP_MAX_CHARS_IN_TAGS,
    PEER_MARKUP_MAX_TAGS,
    PEER_MARKUP_MOST_DRAWN,
    holds_too_much_in_tags,
    markup_within_reach,
)

MAL = "https://mal.example/users/mallory"
PUBLIC = "https://www.w3.org/ns/activitystreams#Public"
MOVIE = {"type": "Movie", "href": "https://mal.example/m/1", "name": "A film"}
UNNAMED_SEASON = {"type": "TVSeason", "href": "https://mal.example/s/1"}
TWO_HUNDRED_KB = "<p><b>" * (200_000 // 6)
# The ellipsis that says it was cut.
MOST_PARSED = PEER_MARKUP_MAX_CHARS + 1


def stored_by_a_stranger(note_id: str, content: str, tag: dict, **rest) -> None:
    """File a note the way a read of a stranger's outbox does."""
    note = {
        **rest,
        "id": note_id,
        "type": "Note",
        "attributedTo": MAL,
        "to": [PUBLIC],
        "published": "2026-11-04T10:00:00Z",
        "content": content,
        "tag": [tag],
    }
    document = {
        "id": MAL,
        "type": "Person",
        "preferredUsername": "mallory",
        "outbox": f"{MAL}/outbox",
    }
    activity = {"id": f"{note_id}/create", "type": "Create", "actor": MAL, "object": note}
    with (
        patch("fedi.services.remote_sync.fetch_actor", return_value=document),
        patch("fedi.services.remote_sync.is_moviebuff_actor", return_value=False),
        patch("fedi.services.remote_sync.is_catalogue_actor", return_value=True),
        patch(
            "fedi.services.remote_sync.collection_pages",
            return_value=iter([([activity], "")]),
        ),
    ):
        sync_remote_actor(MAL)


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class TheFeedParsesABoundedNoteTests(TestCase):
    def setUp(self):
        cache.clear()

    def parsed_for_a_guest(self):
        with patch("fedi.utils.bleach.clean", wraps=bleach.clean) as cleaned:
            page = self.client.get(reverse("network_timeline"))
        self.assertEqual(page.status_code, 200)
        return [len(call.args[0]) for call in cleaned.call_args_list], page

    def test_a_note_with_nothing_else_to_say_is_cut_before_it_is_parsed(self):
        stored_by_a_stranger("https://mal.example/notes/film", TWO_HUNDRED_KB, MOVIE)

        lengths, page = self.parsed_for_a_guest()

        self.assertTrue(lengths, "the note was not drawn")
        self.assertLessEqual(max(lengths), MOST_PARSED)
        self.assertContains(page, "A film")

    def test_a_series_note_with_nothing_else_to_say_is_cut_before_it_is_parsed(self):
        stored_by_a_stranger("https://mal.example/notes/tv", TWO_HUNDRED_KB, UNNAMED_SEASON)

        lengths, _page = self.parsed_for_a_guest()

        self.assertTrue(lengths, "the note was not drawn")
        self.assertLessEqual(max(lengths), MOST_PARSED)


# Nested just shallow enough that Django keeps stripping rather than refusing.
STRIPPED_LAYER_BY_LAYER = ("<" * 45 + "p>" * 45) * (1_000_000 // 135)


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class TheFeedStripsABoundedNoteTests(TestCase):
    def setUp(self):
        cache.clear()

    def stripped_for_a_guest(self):
        with patch("fedi.services.pieces.strip_tags", wraps=strip_tags) as stripped:
            page = self.client.get(reverse("network_timeline"))
        self.assertEqual(page.status_code, 200)
        return [len(call.args[0]) for call in stripped.call_args_list]

    def test_what_a_piece_says_is_cut_before_it_is_stripped(self):
        comment = {
            "type": "Comment",
            "id": "https://mal.example/c/1",
            "content": STRIPPED_LAYER_BY_LAYER,
            "withRegardTo": "https://mal.example/m/1",
        }
        stored_by_a_stranger(
            "https://mal.example/notes/piece", "<p>x</p>", MOVIE, relatedWith=[comment]
        )

        lengths = self.stripped_for_a_guest()

        self.assertTrue(lengths, "the note was not drawn")
        self.assertLessEqual(max(lengths), MOST_PARSED)

    def test_a_warning_is_cut_before_it_is_stripped(self):
        stored_by_a_stranger(
            "https://mal.example/notes/warned",
            "<p>x</p>",
            MOVIE,
            summary=STRIPPED_LAYER_BY_LAYER,
        )

        lengths = self.stripped_for_a_guest()

        self.assertTrue(lengths, "the note was not drawn")
        self.assertLessEqual(max(lengths), MOST_PARSED)


# At each new paragraph the parser rebuilds every formatting element still open, and
# distinct attributes get past its limit of three alike.
FORMATTING_REBUILT_AT_EACH_PARAGRAPH = (
    "<p>" + "".join(f"<b a{n}>" for n in range(700)) + "<p>x" * 3000
)[:PEER_MARKUP_MAX_CHARS]
# Uncut this comes out as about 9.5 MB. Words alone come out as at most this, every
# character a ``&gt;``.
MOST_DRAWN = 4 * MOST_PARSED


def rebuilt_at_each_paragraph(opening: str) -> str:
    """Return a formatting element the parser rebuilds as many times as there may be."""
    return f"<p>{opening}" + "<p>x" * (PEER_MARKUP_MAX_TAGS - 2)


def attributes(count: int, *, first: int = 0) -> str:
    return " ".join(chr(0x4E00 + first + n) for n in range(count))


THE_TAGS_EACH_COSTLY_TO_REBUILD = {
    "ampersands in a link": rebuilt_at_each_paragraph(
        '<a href="https://x.example/' + "&" * 10944 + '">'
    ),
    "a broken number in a link": rebuilt_at_each_paragraph(
        '<a href="https://x.example/&#' + "1" * 10944 + '">'
    ),
    "plain characters in a link": rebuilt_at_each_paragraph(
        '<a href="https://x.example/' + "y" * 10944 + '">'
    ),
    "a > inside a link": rebuilt_at_each_paragraph(
        '<a href="https://x.example/' + ("y" * 1999 + ">") * 5 + '">'
    ),
    "ampersands in rel": rebuilt_at_each_paragraph('<a rel="' + "&" * 10944 + '">'),
    "ampersands in class": rebuilt_at_each_paragraph('<a class="' + "&" * 10944 + '">'),
    "attributes of one tag": rebuilt_at_each_paragraph(f"<b {attributes(5400)}>"),
    "attributes split over five tags": "<p>"
    + "".join(f"<b {attributes(1000, first=n * 1000)}>" for n in range(5))
    + "<p>x" * 250,
    "attributes holding a >": rebuilt_at_each_paragraph(
        "<b " + " ".join(f'{name}=">"' for name in attributes(1700).split()) + ">"
    ),
}
STRIPPED_FOR_EVERY_AMPERSAND = "<" * 49 + "p>" * 49 + "&" * 11853


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class ManyTagsWithinTheLengthTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_a_note_costs_a_guest_a_bounded_page(self):
        for n in range(5):
            stored_by_a_stranger(
                f"https://mal.example/notes/{n}", FORMATTING_REBUILT_AT_EACH_PARAGRAPH, MOVIE
            )

        with patch("fedi.utils.bleach.clean", wraps=bleach.clean) as cleaned:
            page = self.client.get(reverse("network_timeline"))

        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "A film")
        said = [call.args[0] for call in cleaned.call_args_list]
        self.assertEqual(len(said), 5)
        self.assertLessEqual(max(markup.count("<") for markup in said), PEER_MARKUP_MAX_TAGS)
        self.assertLess(len(page.content), 5 * MOST_DRAWN + 200_000)

    def test_an_actor_summary_is_kept_bounded(self):
        defaults = actor_defaults(
            MAL,
            {"id": MAL, "summary": FORMATTING_REBUILT_AT_EACH_PARAGRAPH},
            probe_software=False,
        )

        self.assertLess(len(defaults["summary"]), MOST_DRAWN)
        self.assertTrue(defaults["summary"])

    def test_an_answer_is_kept_bounded(self):
        member = get_user_model().objects.create_user(username="alice", password="pwd")
        member.userprofile.fedi_enabled = True
        member.userprofile.save()
        note_id = "https://example.com/notes/answered"
        FediActivity.objects.create(
            actor=member.fediactor,
            ap_id=f"{note_id}/create",
            object_id=note_id,
            type="Create",
            payload={
                "id": f"{note_id}/create",
                "type": "Create",
                "object": {"id": note_id, "type": "Note", "to": [PUBLIC]},
            },
        )

        answer = ingest_reply(
            {
                "id": "https://mal.example/answers/1",
                "type": "Note",
                "attributedTo": MAL,
                "inReplyTo": note_id,
                "to": [PUBLIC],
                "content": FORMATTING_REBUILT_AT_EACH_PARAGRAPH,
                "published": "2026-11-04T10:00:00Z",
            },
            author={"id": MAL, "preferredUsername": "mallory"},
        )

        self.assertLess(len(answer.content_html), MOST_DRAWN)

    def test_a_piece_is_stripped_within_the_tags_allowed(self):
        comment = {"type": "Comment", "content": STRIPPED_LAYER_BY_LAYER[:PEER_MARKUP_MAX_CHARS]}
        stored_by_a_stranger(
            "https://mal.example/notes/layers", "<p>x</p>", MOVIE, relatedWith=[comment]
        )

        with patch("fedi.services.pieces.strip_tags", wraps=strip_tags) as stripped:
            page = self.client.get(reverse("network_timeline"))

        self.assertEqual(page.status_code, 200)
        said = [call.args[0] for call in stripped.call_args_list]
        self.assertTrue(said, "the note was not drawn")
        self.assertLessEqual(max(markup.count("<") for markup in said), PEER_MARKUP_MAX_TAGS)

    def test_a_note_of_many_pieces_strips_the_first_of_each_kind_and_no_more(self):
        comments = [{"type": "Comment", "content": ("<" * 45 + "p>" * 45) * 88} for _ in range(87)]
        stored_by_a_stranger(
            "https://mal.example/notes/pieces", "<p>x</p>", MOVIE, relatedWith=comments
        )

        with patch("fedi.services.pieces.strip_tags", wraps=strip_tags) as stripped:
            page = self.client.get(reverse("network_timeline"))

        self.assertEqual(page.status_code, 200)
        self.assertLess(stripped.call_count, 10)


class ManyPiecesTests(SimpleTestCase):
    def test_a_repeated_kind_is_not_stripped_again(self):
        note = {"relatedWith": [{"type": "Comment", "content": f"<p>{n}</p>"} for n in range(5)]}

        with patch("fedi.services.pieces.strip_tags", wraps=strip_tags) as stripped:
            self.assertEqual(mark_in(note).review, "0")

        self.assertEqual(stripped.call_count, 1)

    def test_the_first_statement_stands_even_when_it_says_nothing(self):
        note = {"relatedWith": [{"type": "Comment"}, {"type": "Comment", "content": "second"}]}

        self.assertEqual(mark_in(note).review, "")

    def test_only_so_many_pieces_are_read(self):
        chatter = [{"type": "Other"}] * MARK_PIECES_MAX
        status = {"type": "Status", "status": "complete"}

        self.assertEqual(mark_in({"relatedWith": [status, *chatter]}).status, "complete")
        self.assertEqual(mark_in({"relatedWith": [*chatter, status]}).status, "")


class WhatTheCutLeavesTests(SimpleTestCase):
    def test_a_long_review_keeps_all_a_review_is_kept_to(self):
        words = "<p>" + "word " * 8000 + "</p>"
        note = {"relatedWith": [{"type": "Review", "content": words}]}

        self.assertEqual(review_of(note), ("word " * 400)[:MAX_REVIEW_CHARS])

    def test_a_long_list_description_keeps_all_a_description_is_kept_to(self):
        words = "<p>" + "word " * 8000 + "</p>"

        self.assertEqual(len(_description({"content": words})), DESCRIPTION_MAX)

    def test_short_markup_comes_off_as_it_did(self):
        self.assertEqual(markup_stripped("<p>one <b>two</b></p>"), "one two")


class _Markup(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags: list[tuple[str, list]] = []
        self.in_start_tags = 0

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, attrs))
        self.in_start_tags += len(self.get_starttag_text())


def in_rebuilt_tags(cleaned) -> int:
    """Return the most held inside start tags by any markup asked to keep its tags."""
    held = [0]
    for call in cleaned.call_args_list:
        if call.kwargs["tags"]:
            reader = _Markup()
            reader.feed(call.args[0])
            held.append(reader.in_start_tags)
    return max(held)


class TheCutTests(SimpleTestCase):
    def test_markup_within_the_limit_is_kept_whole(self):
        said = "<p>" + "x" * (PEER_MARKUP_MAX_CHARS - 7) + "</p>"

        self.assertEqual(sanitize_remote_html(said), said)

    def test_a_cut_says_so_and_leaves_what_it_opened_closed(self):
        drawn = sanitize_remote_html("<p><b>" + "x" * PEER_MARKUP_MAX_CHARS)

        self.assertTrue(drawn.endswith("…</b></p>"))
        self.assertLess(len(drawn), PEER_MARKUP_MAX_CHARS + 16)

    def test_as_many_tags_as_are_allowed_are_kept_whole(self):
        said = "<br>" * PEER_MARKUP_MAX_TAGS

        self.assertEqual(markup_within_reach(said), said)

    def test_one_tag_past_them_is_cut_before_it_and_says_so(self):
        said = "<br>" * PEER_MARKUP_MAX_TAGS + "<b>more</b>"

        self.assertEqual(markup_within_reach(said), "<br>" * PEER_MARKUP_MAX_TAGS + "…")

    def test_end_tags_count_and_a_tag_left_open_comes_off(self):
        whole = "<i>x</i>" * (PEER_MARKUP_MAX_TAGS // 2 - 1) + "<b>"

        kept = markup_within_reach(whole + '<a href="x' + "<p>more")

        self.assertEqual(kept, whole + "…")

    def test_the_worst_split_of_the_tags_allowed_comes_out_as_its_words(self):
        opened = (PEER_MARKUP_MAX_TAGS - 1) // 2
        said = "<p>" + "".join(f"<b a{n}>" for n in range(opened)) + "<p>x" * 3000

        drawn = sanitize_remote_html(said)

        self.assertNotIn("<", drawn)
        self.assertIn("x", drawn)

    def test_a_review_of_many_paragraphs_is_kept_whole(self):
        said = "<p>A paragraph of a long review.</p>" * 100

        self.assertEqual(markup_within_reach(said), said)

    def test_a_cut_inside_a_tag_draws_no_piece_of_it(self):
        words = "x" * (PEER_MARKUP_MAX_CHARS - 10)

        drawn = sanitize_remote_html(f'{words}<a href="https://mal.example/">link</a>')

        self.assertEqual(drawn, f"{words}…")

    def test_a_lone_angle_bracket_near_the_start_costs_nothing_after_it(self):
        words = "1 < 2 " + "x" * PEER_MARKUP_MAX_CHARS

        self.assertGreater(len(sanitize_remote_html(words)), PEER_MARKUP_MAX_CHARS - 1)

    def test_no_place_to_cut_lets_anything_through(self):
        hostile = (
            '<p>one <a href="javascript:alert(1)" onclick="x()">two</a>'
            '<img src="x" onerror="y()"><script>alert(2)</script>'
            "<!-- three --><span class='a' style='b'>&amp;four</span>"
            '<a href="https://ok.example/" title="a>b">five</a></p>'
        )
        for limit in range(1, len(hostile) + 1):
            with (
                self.subTest(limit=limit),
                patch("fedi.utils_remote.PEER_MARKUP_MAX_CHARS", limit),
            ):
                reader = _Markup()
                reader.feed(sanitize_remote_html(hostile))

                for tag, attrs in reader.tags:
                    self.assertIn(tag, REMOTE_ALLOWED_TAGS)
                    for name, value in attrs:
                        self.assertIn(name, REMOTE_ALLOWED_ATTRS.get(tag, []))
                        self.assertNotIn("javascript", value or "")

    def test_as_many_ampersands_as_are_allowed_are_kept_whole(self):
        said = "&" * PEER_MARKUP_MAX_AMPERSANDS

        self.assertEqual(markup_within_reach(said), said)

    def test_one_ampersand_past_them_is_cut_before_it_and_says_so(self):
        said = "&" * PEER_MARKUP_MAX_AMPERSANDS

        self.assertEqual(markup_within_reach(f"{said}&more"), f"{said}…")

    def test_as_much_inside_tags_as_is_allowed_keeps_its_tags(self):
        said = '<a href="' + "y" * (PEER_MARKUP_MAX_CHARS_IN_TAGS - 11) + '">'

        self.assertEqual(len(said), PEER_MARKUP_MAX_CHARS_IN_TAGS)
        self.assertIn("<a ", sanitize_remote_html(said))

    def test_past_what_tags_may_hold_a_note_is_drawn_as_all_its_words(self):
        address = "y" * PEER_MARKUP_MAX_CHARS_IN_TAGS
        said = f'<p>some words</p><a href="{address}">a link</a><p>and more</p>'

        self.assertEqual(markup_within_reach(said), said)
        self.assertEqual(sanitize_remote_html(said), "some wordsa link\nand more")

    def test_a_tag_nothing_closes_holds_nothing_in_tags(self):
        self.assertFalse(holds_too_much_in_tags(f"<b {attributes(5900)}"))

    def test_many_quoted_values_nothing_closes_hold_nothing_in_tags(self):
        self.assertFalse(holds_too_much_in_tags("<b " + 'a="b" ' * 1990))

    def test_tags_held_before_a_tag_nothing_closes_are_still_counted(self):
        tags = '<a href="' + "y" * (PEER_MARKUP_MAX_CHARS_IN_TAGS - 11) + '">'

        self.assertFalse(holds_too_much_in_tags(tags))
        self.assertTrue(holds_too_much_in_tags(f'{tags}<a href="y">'))
        self.assertFalse(holds_too_much_in_tags(f"{tags}a<b and words"))

    def test_a_quoted_gt_does_not_end_a_tag_for_what_tags_may_hold(self):
        said = '<a href="' + ("y" * 99 + ">") * 41 + '">x</a>'

        self.assertEqual(sanitize_remote_html(said), "x")


@override_settings(ACTIVITYPUB_ENABLED=True, ACTIVITYPUB_DOMAIN="https://example.com")
class WhatARebuiltTagCostsTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_what_reaches_a_parser_is_within_every_cap(self):
        for name, shape in THE_TAGS_EACH_COSTLY_TO_REBUILD.items():
            with (
                self.subTest(name),
                patch("fedi.utils.bleach.clean", wraps=bleach.clean) as cleaned,
            ):
                sanitize_remote_html(shape)

                said = [call.args[0] for call in cleaned.call_args_list]
                self.assertLessEqual(max(kept.count("<") for kept in said), PEER_MARKUP_MAX_TAGS)
                self.assertLessEqual(
                    max(kept.count("&") for kept in said), PEER_MARKUP_MAX_AMPERSANDS
                )
                self.assertLessEqual(in_rebuilt_tags(cleaned), PEER_MARKUP_MAX_CHARS_IN_TAGS)

    def test_it_comes_out_bounded(self):
        for name, shape in THE_TAGS_EACH_COSTLY_TO_REBUILD.items():
            with self.subTest(name):
                self.assertLess(len(sanitize_remote_html(shape)), MOST_DRAWN)

    def test_it_is_kept_bounded_on_an_actor(self):
        for name, shape in THE_TAGS_EACH_COSTLY_TO_REBUILD.items():
            with self.subTest(name):
                defaults = actor_defaults(MAL, {"id": MAL, "summary": shape}, probe_software=False)

                self.assertLess(len(defaults["summary"]), MOST_DRAWN)

    def test_it_is_kept_bounded_on_an_answer(self):
        member = get_user_model().objects.create_user(username="alice", password="pwd")
        member.userprofile.fedi_enabled = True
        member.userprofile.save()
        note_id = "https://example.com/notes/answered"
        FediActivity.objects.create(
            actor=member.fediactor,
            ap_id=f"{note_id}/create",
            object_id=note_id,
            type="Create",
            payload={
                "id": f"{note_id}/create",
                "type": "Create",
                "object": {"id": note_id, "type": "Note", "to": [PUBLIC]},
            },
        )

        for n, (name, shape) in enumerate(THE_TAGS_EACH_COSTLY_TO_REBUILD.items()):
            with self.subTest(name):
                answer = ingest_reply(
                    {
                        "id": f"https://mal.example/answers/{n}",
                        "type": "Note",
                        "attributedTo": MAL,
                        "inReplyTo": note_id,
                        "to": [PUBLIC],
                        "content": shape,
                        "published": "2026-11-04T10:00:00Z",
                    },
                    author={"id": MAL, "preferredUsername": "mallory"},
                )

                self.assertLess(len(answer.content_html), MOST_DRAWN)

    def test_a_guest_page_of_them_is_bounded(self):
        for n, shape in enumerate(THE_TAGS_EACH_COSTLY_TO_REBUILD.values()):
            stored_by_a_stranger(f"https://mal.example/notes/{n}", shape, MOVIE)

        with patch("fedi.utils.bleach.clean", wraps=bleach.clean) as cleaned:
            page = self.client.get(reverse("network_timeline"))

        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "A film")
        said = [call.args[0] for call in cleaned.call_args_list]
        self.assertGreaterEqual(len(said), len(THE_TAGS_EACH_COSTLY_TO_REBUILD))
        self.assertLessEqual(max(markup.count("&") for markup in said), PEER_MARKUP_MAX_AMPERSANDS)
        self.assertLessEqual(in_rebuilt_tags(cleaned), PEER_MARKUP_MAX_CHARS_IN_TAGS)
        self.assertLess(
            len(page.content), len(THE_TAGS_EACH_COSTLY_TO_REBUILD) * MOST_DRAWN + 200_000
        )

    def test_a_guest_page_strips_no_more_ampersands_than_are_allowed(self):
        stored_by_a_stranger(
            "https://mal.example/notes/strip",
            "<p>x</p>",
            MOVIE,
            summary=STRIPPED_FOR_EVERY_AMPERSAND,
            relatedWith=[
                {"type": "Comment", "content": STRIPPED_FOR_EVERY_AMPERSAND},
                {"type": "Review", "content": STRIPPED_FOR_EVERY_AMPERSAND},
            ],
        )

        with patch("fedi.services.pieces.strip_tags", wraps=strip_tags) as stripped:
            page = self.client.get(reverse("network_timeline"))

        self.assertEqual(page.status_code, 200)
        said = [call.args[0] for call in stripped.call_args_list]
        self.assertTrue(said, "the note was not drawn")
        self.assertLessEqual(max(markup.count("&") for markup in said), PEER_MARKUP_MAX_AMPERSANDS)

    def test_a_number_past_what_python_reads_leaves_a_guest_page_standing(self):
        too_long = '<a href="&#' + "1" * 5000 + ';">words</a>'
        self.assertEqual(markup_stripped(too_long), "")
        stored_by_a_stranger(
            "https://mal.example/notes/number",
            too_long,
            MOVIE,
            summary=too_long,
            relatedWith=[{"type": "Comment", "content": too_long}],
        )

        page = self.client.get(reverse("network_timeline"))

        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "A film")


class WhatWouldDrawTooMuchTests(SimpleTestCase):
    def test_it_keeps_its_words_and_no_tag(self):
        said = '<p><a href="https://x.example/' + "y" * 3000 + '">a link<script>alert(1)</script>'
        said += "<p>more" * 250

        self.assertGreater(
            len(bleach.clean(said, tags=REMOTE_ALLOWED_TAGS, attributes=REMOTE_ALLOWED_ATTRS)),
            PEER_MARKUP_MOST_DRAWN,
        )

        drawn = sanitize_remote_html(said)

        self.assertNotIn("<", drawn)
        self.assertNotIn(">", drawn)
        self.assertIn("a link", drawn)
        self.assertIn("more", drawn)
        self.assertLess(len(drawn), PEER_MARKUP_MOST_DRAWN)

    def test_what_draws_as_much_as_is_allowed_keeps_its_tags(self):
        said = "<p>" + "x" * 1000 + "</p>"

        with patch("fedi.utils.PEER_MARKUP_MOST_DRAWN", len(said)):
            self.assertEqual(sanitize_remote_html(said), said)


class WhatAnHonestNoteHoldsTests(SimpleTestCase):
    MASTODON_LINK = (
        '<a href="https://example.social/@someone/112233445566778899" target="_blank" '
        'rel="nofollow noopener noreferrer" translate="no"><span class="invisible">https://'
        '</span><span class="ellipsis">example.social/@someone/1122</span>'
        '<span class="invisible">33445566778899</span></a>'
    )

    def assert_drawn_whole(self, said):
        self.assertEqual(markup_within_reach(said), said)
        self.assertEqual(
            sanitize_remote_html(said),
            bleach.clean(said, tags=REMOTE_ALLOWED_TAGS, attributes=REMOTE_ALLOWED_ATTRS),
        )

    def assert_drawn_as_all_its_words(self, said):
        self.assertEqual(markup_within_reach(said), said)
        self.assertEqual(markup_stripped(said), strip_tags(said))
        self.assertEqual(
            "".join(sanitize_remote_html(said).split()),
            "".join(bleach.clean(strip_tags(said)).split()),
        )

    def test_a_reply_opening_on_many_mentions_keeps_its_sentence(self):
        mention = (
            '<span class="h-card" translate="no"><a href="https://example.social/@someone" '
            'class="u-url mention">@<span>someone</span></a></span> '
        )
        said = "<p>" + mention * 34 + "et voici ma réponse</p>"

        self.assertTrue(holds_too_much_in_tags(said))
        self.assert_drawn_as_all_its_words(said)
        drawn = sanitize_remote_html(said)
        self.assertEqual(drawn.count("@someone"), 34)
        self.assertTrue(drawn.endswith("et voici ma réponse"))

    def test_a_note_of_many_links_keeps_its_closing_line(self):
        said = f"<p>Voir {self.MASTODON_LINK}.</p>" * 20 + "<p>La dernière ligne.</p>"

        self.assertTrue(holds_too_much_in_tags(said))
        self.assert_drawn_as_all_its_words(said)
        self.assertTrue(sanitize_remote_html(said).endswith("La dernière ligne."))

    def test_a_heart_with_a_long_comment_after_it_is_kept_whole(self):
        said = "Quel film <3 " + "et encore des mots " * 150

        self.assert_drawn_whole(said)
        self.assertEqual(markup_stripped(said), strip_tags(said))
        self.assertIn("Quel film <3", markup_stripped(said))

    def test_a_comparison_with_no_space_and_nothing_closing_it_is_kept_whole(self):
        said = '<a href="https://x.example/">Un lien</a>. Si a<b alors '
        said += "et encore des mots " * 300

        self.assertTrue(len(said) > PEER_MARKUP_MAX_CHARS_IN_TAGS)
        self.assert_drawn_whole(said)
        drawn = sanitize_remote_html(said)
        self.assertIn('<a href="https://x.example/">Un lien</a>', drawn)
        self.assertIn("a&lt;b alors et encore", drawn)

    def test_a_comparison_with_no_space_and_a_tag_far_after_it_keeps_the_words_after(self):
        said = "Si a<b alors " + "et encore des mots " * 300 + "<b>enfin</b> la fin"

        self.assertTrue(sanitize_remote_html(said).endswith("enfin la fin"))
        self.assertTrue(markup_stripped(said).endswith("enfin la fin"))

    def test_a_comparison_with_a_long_comment_after_it_is_kept_whole(self):
        said = "Si a < b alors " + "et encore des mots " * 600

        self.assert_drawn_whole(said)
        self.assertEqual(markup_stripped(said), strip_tags(said))

    def test_a_long_review_escaping_every_apostrophe_is_kept_whole(self):
        sentence = "C&#39;est un film qu&#39;on aime et dont on reparle encore après la séance. "
        said = "<p>" + sentence * (PEER_MARKUP_MAX_CHARS // len(sentence) - 1) + "</p>"

        self.assertGreater(len(said), PEER_MARKUP_MAX_CHARS - 500)
        self.assert_drawn_whole(said)

    def test_a_note_of_ten_links_in_paragraphs_is_kept_whole(self):
        said = f"<p>Voir {self.MASTODON_LINK} pour la suite.</p>" * 10

        self.assert_drawn_whole(said)

    def test_a_review_of_a_hundred_paragraphs_in_bold_is_kept_whole(self):
        said = "<p><b>Un titre</b> et un <em>paragraphe</em> de plus.</p>" * 36

        self.assert_drawn_whole(said)
