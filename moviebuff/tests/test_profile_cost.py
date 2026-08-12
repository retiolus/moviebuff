"""What a page of somebody's movies costs to answer."""

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from movies.models import Movie, Watched, Watchlist


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class ScrollingCostsLessThanArrivingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user(
            username="alice", password="pwd"
        )
        for index in range(20):
            movie = Movie.objects.create(
                title=f"Movie {index}", overview="", tmdb_poster_path=""
            )
            Watchlist.objects.create(user=cls.user, movie=movie)
            Watched.objects.create(
                user=cls.user, movie=movie, watched_date=timezone.now()
            )

    def queries_for(self, url, **kwargs):
        with CaptureQueriesContext(connection) as captured:
            self.client.get(url, **kwargs)
        return [q["sql"] for q in captured.captured_queries]

    def test_a_continuation_does_not_pay_for_the_tabs_it_does_not_draw(self):
        # The strip of tabs is the only thing that reads the counts, so a
        # request for twelve more posters — which draws no strip — is handed
        # them unrun and never asks for them.
        self.client.force_login(self.user)
        url = reverse("actor", args=["alice"]) + "?tab=watchlist"

        arriving = self.queries_for(url)
        scrolling = self.queries_for(url + "&page=2", headers={"hx-request": "true"})

        counting = [q for q in arriving if "COUNT" in q.upper()]
        self.assertTrue(counting, "the tabs are supposed to be counting something")
        self.assertLess(len(scrolling), len(arriving))
