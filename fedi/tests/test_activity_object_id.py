"""Which note an activity carries, recorded as a column rather than looked up.

An edit federates as a second activity holding the first one's object
(ActivityPub §6.3), so telling two activities about the same note apart is what
every feed does before it draws anything. The answer lives in ``object_id``,
settled when the activity is stored — and these tests hold it to that, because
the failure is quiet: an activity that names no note belongs to no feed.
"""

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from fedi.models import FediActivity, note_id_of
from movies.models import Movie, Watched


class ReadingTheNoteOutOfAPayloadTests(TestCase):
    def test_an_activity_carrying_an_object_names_it(self):
        payload = {"type": "Create", "object": {"id": "https://example.com/n/1"}}
        self.assertEqual(note_id_of(payload), "https://example.com/n/1")

    def test_a_delete_names_its_target_as_a_bare_iri(self):
        payload = {"type": "Delete", "object": "https://example.com/n/1"}
        self.assertEqual(note_id_of(payload), "https://example.com/n/1")

    def test_an_activity_about_nothing_names_nothing(self):
        self.assertEqual(note_id_of({"type": "Accept"}), "")
        self.assertEqual(note_id_of({"type": "Create", "object": {}}), "")
        self.assertEqual(note_id_of("not a payload at all"), "")


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class TheColumnFollowsThePayloadTests(TestCase):
    """Whatever rewrites an activity rewrites what the feeds group it by.

    Both places that edit an activity in place name the columns they touched,
    and a column left out of that list is a column that never reaches the
    database. The note is derived from the payload, so it travels with it.
    """

    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="alice", password="pwd"
        )
        self.actor = self.user.fediactor
        profile = self.user.userprofile
        profile.fedi_enabled = True
        profile.fedi_rating_review = True
        profile.save()
        self.movie = Movie.objects.create(
            title="The Movie", overview="", tmdb_poster_path=""
        )

    def stored(self):
        return FediActivity.objects.get(actor=self.actor)

    def test_a_viewing_names_the_note_it_carries(self):
        Watched.objects.create(
            user=self.user, movie=self.movie, rating=4, watched_date=timezone.now()
        )

        row = self.stored()
        self.assertEqual(row.object_id, row.payload["object"]["id"])
        self.assertNotEqual(row.object_id, "")

    def test_correcting_a_grade_leaves_the_note_where_it_was(self):
        watched = Watched.objects.create(
            user=self.user, movie=self.movie, rating=4, watched_date=timezone.now()
        )
        before = self.stored().object_id

        watched.rating = 5
        watched.save()

        row = self.stored()
        self.assertEqual(row.type, "Update")
        self.assertEqual(row.object_id, before)
        self.assertEqual(row.object_id, row.payload["object"]["id"])

    def test_a_withdrawal_still_names_the_note_it_withdraws(self):
        watched = Watched.objects.create(
            user=self.user, movie=self.movie, rating=4, watched_date=timezone.now()
        )
        before = self.stored().object_id

        watched.delete()

        # A Delete names its target as a bare IRI rather than as an object.
        row = self.stored()
        self.assertEqual(row.type, "Delete")
        self.assertEqual(row.object_id, before)
