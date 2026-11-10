"""A peer's review is shown on a title's page only when it was written for everyone.

A film's page is read by anyone. A review written for its author's followers
reached this server for them, and was listed under "from other servers" and
counted in the Fediverse average all the same.
"""

from django.test import TestCase

from fedi.models import FediRemoteActor, FediRemoteReview
from fedi.services.movies import upsert_remote_review
from movies.models import Movie
from movies.selectors import federated_rating, federated_reviews

PUBLIC = "https://www.w3.org/ns/activitystreams#Public"
BOB = "https://peer.example/users/bob"


class ReviewAudienceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.peer = FediRemoteActor.objects.create(
            id=BOB, username="bob", host="peer.example", is_moviebuff=True
        )
        cls.movie = Movie.objects.create(tmdb_id=1, title="Gladiator", overview="")
        cls.counter = 0

    def review(self, *, to, rating=4.0, text="Loved it"):
        self.counter += 1
        return upsert_remote_review(
            self.peer,
            {
                "id": f"{BOB}/notes/{self.counter}",
                "type": "Note",
                "movie": {"tmdb_id": self.movie.tmdb_id},
                "rating": rating,
                "review": text,
                "to": list(to),
            },
            allow_fetch=False,
        )

    def test_who_a_review_was_for_is_kept(self):
        self.assertEqual(self.review(to=[PUBLIC]).audience, "public")
        self.assertEqual(self.review(to=[f"{BOB}/followers"]).audience, "followers")

    def test_a_review_for_followers_is_not_listed_on_the_film(self):
        self.review(to=[f"{BOB}/followers"], text="for my followers")

        self.assertFalse(federated_reviews(self.movie, viewer=None).exists())

    def test_nor_counted_in_its_average(self):
        self.review(to=[f"{BOB}/followers"], rating=1.0)

        self.assertEqual(federated_rating(self.movie), (None, 0))

    def test_a_public_one_is_both(self):
        self.review(to=[PUBLIC], rating=4.0)

        self.assertEqual(federated_reviews(self.movie, viewer=None).count(), 1)
        self.assertEqual(federated_rating(self.movie), (4.0, 1))

    def test_a_review_stored_by_code_that_knew_nothing_of_audiences_is_hidden(self):
        """The narrowest default: shown to nobody rather than to everyone unasked."""
        FediRemoteReview.objects.create(
            ap_id=f"{BOB}/notes/old", remote_actor=self.peer, movie=self.movie, review="?"
        )

        self.assertFalse(federated_reviews(self.movie, viewer=None).exists())
