"""The post a member writes to share their recap: what goes out on the wire."""

from unittest.mock import patch

from django.test import TestCase, override_settings

from fedi.audience import AS_PUBLIC, Visibility
from fedi.services.recap_notes import recap_content, write_recap_note
from notifications.tests.harness import a_member

LINK = "https://moviebuff.example/recap/abc123def/"


@override_settings(ACTIVITYPUB_ENABLED=True)
class RecapNoteTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.member = a_member("rosa")

    def write(self, visibility=Visibility.PUBLIC, text="My year <3"):
        with patch("fedi.services.recap_notes.enqueue_fanout") as fanout:
            with self.captureOnCommitCallbacks(execute=True):
                act = write_recap_note(
                    owner=self.member, text=text, link=LINK, visibility=visibility
                )
        return act, fanout

    def test_a_public_post_is_a_plain_note_carrying_the_words_and_the_link(self):
        act, fanout = self.write()
        note = act.payload["object"]
        self.assertEqual((act.payload["type"], note["type"]), ("Create", "Note"))
        self.assertIn(AS_PUBLIC, note["to"])
        self.assertEqual(note["content"], f'<p>My year &lt;3</p><p><a href="{LINK}">{LINK}</a></p>')
        self.assertNotIn("relatedWith", note)
        fanout.assert_called_once_with(act)

    def test_a_post_for_followers_is_addressed_to_them_alone(self):
        act, _ = self.write(Visibility.FOLLOWERS)
        note = act.payload["object"]
        self.assertNotIn(AS_PUBLIC, note["to"] + note.get("cc", []))
        self.assertEqual(act.visibility, Visibility.FOLLOWERS)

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
