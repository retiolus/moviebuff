"""When a card says a post was written."""

from datetime import UTC, datetime, timedelta

from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from fedi.cards import build_card, note_published, note_watched_precision


class NotePublishedTests(SimpleTestCase):
    def test_the_note_says_when_it_was_written(self):
        received = timezone.now()
        written = datetime(2026, 8, 1, 9, 30, tzinfo=UTC)
        obj = {"published": written.isoformat()}
        self.assertEqual(note_published(obj, received), written)

    def test_a_note_that_says_nothing_falls_back_to_when_it_arrived(self):
        received = timezone.now()
        self.assertEqual(note_published({}, received), received)
        self.assertEqual(note_published({"published": "not a date"}, received), received)

    def test_a_time_without_a_zone_is_read_as_utc(self):
        obj = {"published": "2026-08-01T09:30:00"}
        self.assertEqual(
            note_published(obj, timezone.now()),
            datetime(2026, 8, 1, 9, 30, tzinfo=UTC),
        )

    def test_a_note_cannot_claim_to_have_been_written_after_it_arrived(self):
        # A note may claim any time: holding it to today disproves a claim to have been written
        # tomorrow.
        received = timezone.now()
        obj = {"published": (received + timedelta(days=1)).isoformat()}
        self.assertEqual(note_published(obj, received), received)


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class CardTimeTests(TestCase):
    def test_a_card_is_dated_by_its_author_and_not_by_our_inbox(self):
        # A peer's post is stored on arrival, which can be days after it was written (a server
        # catching up, a retried delivery).
        written = datetime(2026, 8, 1, 9, 30, tzinfo=UTC)
        arrived = datetime(2026, 8, 15, 18, 0, tzinfo=UTC)
        obj = {
            "id": "https://peer.example/notes/1",
            "content": "Watched something",
            "published": written.isoformat(),
        }
        self.assertEqual(build_card(obj, created=arrived)["created"], written)

    def test_a_tv_entry_is_dated_the_same_way(self):
        written = datetime(2026, 8, 1, 9, 30, tzinfo=UTC)
        obj = {
            "id": "https://peer.example/notes/2",
            "content": "Watched something",
            "published": written.isoformat(),
            "tv": {"type": "show", "tmdb_id": 95396},
            "tag": [
                {
                    "type": "TVShow",
                    "href": "https://peer.example/tv/1",
                    "name": "Severance",
                }
            ],
            "watchState": "complete",
        }
        card = build_card(obj, created=datetime(2026, 8, 15, 18, 0, tzinfo=UTC))
        self.assertEqual(card["created"], written)

    def test_a_post_of_ours_is_dated_when_it_was_posted(self):
        posted = timezone.now()
        obj = {"id": "https://example.com/notes/1", "content": "Watched something"}
        self.assertEqual(build_card(obj, created=posted)["created"], posted)


class RoughViewingDateTests(TestCase):
    """A month or a year still travels as a day, and the sentence says which it is."""

    def precision(self, sentence):
        return note_watched_precision({"content": f'Watched <a href="x">Heat (1995)</a>{sentence}'})

    def test_the_sentence_says_how_precise_the_day_is(self):
        self.assertEqual(self.precision(" in 2015."), "year")
        self.assertEqual(self.precision(" in March 2015."), "month")
        self.assertEqual(self.precision(" on 2015-03-12."), "day")

    def test_a_note_that_says_how_rough_its_day_is_is_taken_at_its_word(self):
        # Its sentence follows the review's language, so the field is all a
        # reader has to go on: "en mars 2015" is no English a pattern can match.
        for said in ("month", "year"):
            with self.subTest(said=said):
                obj = {
                    "content": 'Vu <a href="x">Heat (1995)</a> en mars 2015.',
                    "startTimePrecision": said,
                }
                self.assertEqual(note_watched_precision(obj), said)

    def test_a_precision_nobody_spells_falls_back_on_the_sentence(self):
        obj = {
            "content": 'Watched <a href="x">Heat (1995)</a> in 2015.',
            "startTimePrecision": "decade",
        }
        self.assertEqual(note_watched_precision(obj), "year")

    def test_a_year_in_the_title_is_not_taken_for_the_date(self):
        obj = {"content": 'Watched <a href="x">Blade Runner 2049 in 2049</a> on 2015-03-12.'}
        self.assertEqual(note_watched_precision(obj), "day")
