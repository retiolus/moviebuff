"""A peer's entry is shown on a series' page only when it was written for everyone.

The series' side of fedi/tests/test_review_audience.py.
"""

from django.test import TestCase

from fedi.models import FediRemoteActor
from tv.models import FediRemoteTvReview, TvShow
from tv.selectors import remote_rating, remote_reviews

BOB = "https://peer.example/users/bob"


class SeriesReviewAudienceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.peer = FediRemoteActor.objects.create(
            id=BOB, username="bob", host="peer.example", is_moviebuff=True
        )

    def test_a_series_page_holds_to_the_same(self):
        show = TvShow.objects.create(tmdb_id=2, title="Severance")
        FediRemoteTvReview.objects.create(
            ap_id=f"{BOB}/notes/tv1",
            remote_actor=self.peer,
            show=show,
            rating=5.0,
            review="for my followers",
            audience="followers",
        )

        self.assertFalse(remote_reviews(show, viewer=None).exists())
        self.assertEqual(remote_rating(show)[1], 0)
