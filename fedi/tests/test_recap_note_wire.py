"""The post a member writes to share their recap: what goes out on the wire, and how it is drawn."""

from unittest.mock import patch

from django.test import SimpleTestCase, TestCase, override_settings

from fedi.audience import AS_PUBLIC, Visibility
from fedi.cards import RECAP, build_card
from fedi.models import FediActivity
from fedi.services.accounts import LIMIT
from fedi.services.notes import withdraw_note
from fedi.services.recap_notes import Picture, recap_content, write_recap_note
from fedi.utils import AP_CONTEXT
from notifications.tests.harness import a_member

LINK = "https://moviebuff.example/recap/abc123def/"
STORY = Picture(
    url="https://moviebuff.example/recap/abc123def/stories/summary.png",
    description="The year 2025 of @rosa on MovieBuff: 5 movies.",
    width=1080,
    height=1920,
)


@override_settings(ACTIVITYPUB_ENABLED=True)
class RecapNoteTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.member = a_member("rosa")

    def write(self, visibility=Visibility.PUBLIC, text="My year <3", pictures=(), year=2025):
        with patch("fedi.utils.enqueue_fanout") as fanout:
            with self.captureOnCommitCallbacks(execute=True):
                act = write_recap_note(
                    owner=self.member,
                    text=text,
                    link=LINK,
                    year=year,
                    visibility=visibility,
                    pictures=pictures,
                )
        return act, fanout

    def test_a_public_post_is_a_plain_note_carrying_the_words_and_the_link(self):
        act, fanout = self.write()
        note = act.payload["object"]
        self.assertEqual((act.payload["type"], note["type"]), ("Create", "Note"))
        self.assertIn(AS_PUBLIC, note["to"])
        self.assertEqual(note["content"], f'<p>My year &lt;3</p><p><a href="{LINK}">{LINK}</a></p>')
        self.assertEqual(note["recap"], {"year": 2025, "href": LINK})
        self.assertEqual(AP_CONTEXT[1]["recap"], "moviebuff:recap")
        self.assertNotIn("attachment", note)
        self.assertNotIn("relatedWith", note)
        fanout.assert_called_once_with(act)

    def test_each_picture_goes_as_an_image_with_its_description(self):
        act, _ = self.write(pictures=(STORY,))
        self.assertEqual(
            act.payload["object"]["attachment"],
            [
                {
                    "type": "Image",
                    "mediaType": "image/png",
                    "url": STORY.url,
                    "name": STORY.description,
                    "width": 1080,
                    "height": 1920,
                }
            ],
        )

    def test_a_post_for_followers_is_addressed_to_them_alone(self):
        act, _ = self.write(Visibility.FOLLOWERS)
        note = act.payload["object"]
        self.assertNotIn(AS_PUBLIC, note["to"] + note.get("cc", []))
        self.assertEqual(act.visibility, Visibility.FOLLOWERS)

    def test_posting_again_for_the_same_readers_edits_the_post_standing(self):
        first, _ = self.write()
        written = dict(first.payload["object"])
        again, fanout = self.write(text="My whole year", pictures=(STORY,))
        note = again.payload["object"]
        self.assertEqual(again.pk, first.pk)
        self.assertEqual((again.type, again.payload["type"]), ("Update", "Update"))
        self.assertTrue(again.payload["id"].startswith(f"{written['id']}#updates/"))
        self.assertEqual((note["id"], note["published"]), (written["id"], written["published"]))
        self.assertIn("updated", note)
        self.assertIn("My whole year", note["content"])
        self.assertEqual(note["attachment"][0]["url"], STORY.url)
        fanout.assert_called_once_with(again)

    def test_other_readers_or_a_deleted_post_get_a_new_one_and_other_years_stay(self):
        last_year, _ = self.write(year=2024)
        first, _ = self.write()
        moved, _ = self.write(Visibility.FOLLOWERS)
        first.refresh_from_db()
        self.assertEqual(first.type, "Delete")
        self.assertIsNotNone(first.deleted_at)
        self.assertEqual(moved.type, "Create")
        withdraw_note(self.member, moved, moved.payload["object"]["id"])
        fresh, _ = self.write(Visibility.FOLLOWERS)
        self.assertEqual(fresh.type, "Create")
        self.assertEqual(len({first.pk, moved.pk, fresh.pk}), 3)
        self.assertEqual(FediActivity.objects.get(pk=last_year.pk).type, "Create")

    def test_a_limit_moved_since_the_post_gives_a_new_one_for_the_readers_it_now_reaches(self):
        free, _ = self.write()
        with patch("fedi.services.domains.account_block_of", return_value=LIMIT):
            limited, _ = self.write()
        lifted, _ = self.write()
        free.refresh_from_db()
        limited.refresh_from_db()
        self.assertEqual((free.type, limited.type), ("Delete", "Delete"))
        self.assertEqual(limited.visibility, Visibility.UNLISTED)
        self.assertEqual((lifted.type, lifted.visibility), ("Create", Visibility.PUBLIC))

    def test_the_post_answers_at_its_own_address(self):
        act, _ = self.write()
        note_id = act.payload["object"]["id"]
        path = "/" + note_id.split("://", 1)[1].split("/", 1)[1]
        response = self.client.get(path, HTTP_ACCEPT="application/activity+json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["id"], note_id)

    def test_words_keep_their_paragraphs_and_lose_their_markup(self):
        self.assertEqual(
            recap_content("one\n\n<b>two</b>", LINK),
            f'<p>one</p><p>&lt;b&gt;two&lt;/b&gt;</p><p><a href="{LINK}">{LINK}</a></p>',
        )


@override_settings(ACTIVITYPUB_DOMAIN="https://moviebuff.example")
class RecapCardTests(SimpleTestCase):
    def note(self, **changed):
        return {
            "id": "https://moviebuff.example/notes/1",
            "type": "Note",
            "content": recap_content("My year", LINK),
            "recap": {"year": 2025, "href": LINK},
            "attachment": [
                {
                    "type": "Image",
                    "url": STORY.url,
                    "name": "All of it",
                    "width": 1080,
                    "height": 1920,
                },
                {"type": "Image", "url": LINK + "card.png", "width": 1200, "height": 630},
            ],
            **changed,
        }

    def test_a_note_sharing_a_recap_is_drawn_as_one_with_its_words_and_pictures(self):
        card = build_card(self.note())
        self.assertEqual((card["kind"], card["year"], card["href"]), (RECAP, 2025, LINK))
        self.assertEqual(card["content_html"], "<p>My year</p>")
        self.assertEqual(
            card["pictures"],
            [
                {"url": STORY.url, "description": "All of it", "wide": False},
                {"url": LINK + "card.png", "description": "", "wide": True},
            ],
        )

    def test_only_a_recap_and_pictures_served_where_the_note_was_written_are_drawn(self):
        elsewhere = "https://tracker.example/recap/abc/"
        for changed in [
            {"recap": {"year": 2025, "href": elsewhere}},
            {"recap": {"year": "next", "href": LINK}},
            {"recap": {"year": 99999, "href": LINK}},
            {"recap": LINK},
            {"recap": {"year": 2025, "href": "https://tracker.example\\@moviebuff.example/r/"}},
            {"recap": {"year": 2025, "href": LINK.replace("https", "http")}},
        ]:
            with self.subTest(changed=changed):
                self.assertNotEqual(build_card(self.note(**changed))["kind"], RECAP)
        far = [
            {"type": "Image", "url": elsewhere + "pixel.png"},
            {"type": "Image", "url": STORY.url.replace("https", "http")},
        ]
        many = [{"type": "Image", "url": f"{LINK}{n}.png"} for n in range(6)]
        self.assertEqual(build_card(self.note(attachment=far))["pictures"], [])
        self.assertEqual(
            [each["url"] for each in build_card(self.note(attachment=far + many))["pictures"]],
            [f"{LINK}{n}.png" for n in range(4)],
        )
