"""Entries published before the pieces existed have to be said again to be filed.

A catalogue reads the work out of ``tag`` and the entry out of ``relatedWith``.
Everything published before the pieces were built carries only the first, so a
catalogue shows the sentence and records nothing. Repairing the stored payload is
half of it; the other half is an ``Update``, because a peer that already holds a
post never re-reads it.
"""

from io import StringIO
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase, override_settings

from fedi.models import FediActivity


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class BackfillEntryPiecesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(username="alice", password="pwd")
        cls.actor = cls.user.fediactor

    # --- Fixtures ----------------------------------------------------------

    def store(self, note: dict, **fields) -> FediActivity:
        activity_id = f"https://example.com/activities/{uuid4()}"
        return FediActivity.objects.create(
            actor=self.actor,
            ap_id=activity_id,
            type="Create",
            payload={"id": activity_id, "type": "Create", "object": note},
            **fields,
        )

    def note(self, **extra) -> dict:
        """An entry as this server raised them before ``relatedWith`` existed."""
        note_id = f"https://example.com/notes/{uuid4()}"
        return {
            "id": note_id,
            "type": "Note",
            "attributedTo": self.actor.actor_id,
            "url": note_id,
            "content": "Watched Dune (2021) on 2026-01-04.",
            "published": "2026-01-04T21:00:00+00:00",
            "tag": [
                {
                    "type": "Movie",
                    "href": "https://example.com/movies/details/12/",
                    "name": "Dune (2021)",
                }
            ],
            **extra,
        }

    def run_command(self, *args) -> str:
        out = StringIO()
        call_command("backfill_entry_pieces", *args, stdout=out)
        return out.getvalue()

    def pieces(self, activity) -> list[dict]:
        activity.refresh_from_db()
        return activity.payload["object"].get("relatedWith") or []

    # --- What gains pieces --------------------------------------------------

    def test_a_film_marked_watched_gains_a_status(self):
        activity = self.store(self.note(movieAction="watched"))

        self.run_command()

        pieces = self.pieces(activity)
        self.assertEqual([piece["type"] for piece in pieces], ["Status"])
        self.assertEqual(pieces[0]["status"], "complete")
        self.assertEqual(pieces[0]["withRegardTo"], "https://example.com/movies/details/12/")

    def test_a_grade_and_a_review_become_their_own_pieces(self):
        activity = self.store(
            self.note(movieAction="watched", rating=4.5, review="The silence between the dunes.")
        )

        self.run_command()

        pieces = self.pieces(activity)
        self.assertEqual([piece["type"] for piece in pieces], ["Status", "Rating", "Comment"])
        # Their default worst is 1, so a scale left implicit is read wrong.
        self.assertEqual(pieces[1]["worst"], 0.5)
        self.assertEqual(pieces[1]["best"], 5)

    def test_a_watchlist_entry_is_filed_under_their_word_for_it(self):
        activity = self.store(self.note(movieAction="watchlist"))

        self.run_command()

        self.assertEqual(self.pieces(activity)[0]["status"], "wishlist")

    def test_a_note_from_before_movieaction_is_read_out_of_its_sentence(self):
        # The oldest entries declare nothing at all; the sentence is all they have.
        activity = self.store(self.note(content="Added <a>Dune</a> to watchlist"))

        self.run_command()

        self.assertEqual(self.pieces(activity)[0]["status"], "wishlist")

    def test_a_series_reads_the_standing_it_already_declared(self):
        activity = self.store(
            self.note(
                watchState="dropped",
                content="Dropped Severance.",
                tag=[{"type": "TVShow", "href": "https://example.com/tv/show/1/", "name": "S"}],
            )
        )

        self.run_command()

        self.assertEqual(self.pieces(activity)[0]["status"], "dropped")

    def test_every_piece_carries_the_id_and_the_day_they_read_unguarded(self):
        activity = self.store(self.note(movieAction="watched", rating=3.0, review="Fine."))

        self.run_command()

        for piece in self.pieces(activity):
            self.assertTrue(piece["id"])
            self.assertEqual(piece["published"], "2026-01-04T21:00:00+00:00")

    # --- What is left alone -------------------------------------------------

    def test_an_entry_that_already_has_pieces_is_not_touched_again(self):
        activity = self.store(self.note(movieAction="watched"))
        self.run_command("--deliver")
        activity.refresh_from_db()
        said = activity.payload["object"]["updated"]

        self.run_command("--deliver")

        activity.refresh_from_db()
        self.assertEqual(activity.payload["object"]["updated"], said)

    def test_an_answer_is_not_an_entry_and_gains_nothing(self):
        activity = self.store(
            {
                "id": f"https://example.com/notes/{uuid4()}",
                "type": "Note",
                "content": "Agreed, the second half drags.",
                "published": "2026-01-04T21:00:00+00:00",
                "inReplyTo": "https://remote.example/notes/1",
            }
        )

        self.run_command()

        self.assertEqual(self.pieces(activity), [])

    def test_an_entry_naming_no_work_gains_nothing(self):
        note = self.note(movieAction="watched")
        note.pop("tag")
        activity = self.store(note)

        self.run_command()

        self.assertEqual(self.pieces(activity), [])

    def test_a_withdrawn_post_is_left_where_it_was(self):
        activity = self.store(self.note(movieAction="watched"))
        FediActivity.objects.filter(pk=activity.pk).update(type="Delete")

        self.run_command()

        self.assertEqual(self.pieces(activity), [])

    # --- Saying it again ----------------------------------------------------

    def test_without_deliver_the_payload_is_repaired_and_nobody_is_told(self):
        activity = self.store(self.note(movieAction="watched"))
        was = activity.ap_id

        output = self.run_command()

        activity.refresh_from_db()
        self.assertEqual(activity.type, "Create")
        self.assertEqual(activity.ap_id, was)
        self.assertNotIn("updated", activity.payload["object"])
        self.assertIn("--deliver", output)

    def test_deliver_says_the_entry_again_under_a_new_activity(self):
        activity = self.store(self.note(movieAction="watched"))
        was = activity.ap_id

        self.run_command("--deliver")

        activity.refresh_from_db()
        self.assertEqual(activity.type, "Update")
        self.assertEqual(activity.payload["type"], "Update")
        self.assertNotEqual(activity.ap_id, was)
        self.assertEqual(activity.payload["id"], activity.ap_id)

    def test_the_update_carries_a_fresh_updated_or_it_is_dropped_unread(self):
        # A catalogue compares the arriving entry's ``updated`` against the one it
        # holds and keeps the older; the day of the entry stays in ``published``.
        activity = self.store(self.note(movieAction="watched"))

        self.run_command("--deliver")

        activity.refresh_from_db()
        note = activity.payload["object"]
        self.assertIn("updated", note)
        self.assertGreater(note["updated"], note["published"])
        self.assertEqual(note["published"], "2026-01-04T21:00:00+00:00")

    def test_a_note_written_by_an_import_is_repaired_but_stays_quiet(self):
        activity = self.store(self.note(movieAction="watched"), backfilled=True)

        output = self.run_command("--deliver")

        activity.refresh_from_db()
        self.assertTrue(self.pieces(activity))
        self.assertEqual(activity.type, "Create")
        self.assertIn("1 repaired, 0 republished", output)

    # --- Running it in hand-sized pieces ------------------------------------

    def test_a_dry_run_writes_nothing(self):
        activity = self.store(self.note(movieAction="watched"))

        output = self.run_command("--dry-run")

        self.assertEqual(self.pieces(activity), [])
        self.assertIn("1 would be repaired", output)

    def test_a_limit_stops_the_run_where_it_was_asked_to(self):
        for _ in range(3):
            self.store(self.note(movieAction="watched"))

        self.run_command("--limit", "2")

        repaired = [
            row for row in FediActivity.objects.all() if "relatedWith" in row.payload["object"]
        ]
        self.assertEqual(len(repaired), 2)
