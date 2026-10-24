"""A hashtag is a link and a declaration, not a run of text.

The words a viewing ends on reached Mastodon as characters: nothing linked them,
nothing declared them, and a server that files posts by word had nothing to file
ours under. What makes them real is the ``tag`` array (ActivityStreams 2.0 §4.6,
``Hashtag`` as Mastodon spells it); what makes them clickable is the anchor in
the sentence. The two have to name the same words.
"""

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone

from fedi.models import FediActivity
from fedi.services.pieces import CATALOGUE_TYPES
from movies.models import Movie, Watched
from tv.models import TvShow, TvWatch

HASHTAG = "Hashtag"


@override_settings(
    ACTIVITYPUB_ENABLED=True,
    ACTIVITYPUB_DOMAIN="https://example.com",
    ROOT_URLCONF="moviebuff.urls",
)
class HashtagTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = get_user_model().objects.create_user(username="alice", password="pwd")
        profile = self.user.userprofile
        profile.fedi_enabled = True
        profile.save()
        self.movie = Movie.objects.create(
            tmdb_id=152601, title="Her", release_date="2013-12-18", tmdb_poster_path="/her.jpg"
        )
        self.show = TvShow.objects.create(tmdb_id=95396, title="Severance")

    def last_note(self) -> dict:
        return FediActivity.objects.order_by("-id").first().payload["object"]

    def hashtags(self, note: dict) -> list[str]:
        return [tag["name"] for tag in note["tag"] if tag.get("type") == HASHTAG]

    def test_a_viewing_declares_the_words_it_ends_on(self):
        Watched.objects.create(
            user=self.user, movie=self.movie, watched_date=timezone.now(), rating=4.0
        )
        note = self.last_note()

        self.assertEqual(self.hashtags(note), ["#Movie", "#Watched", "#Rated"])

    def test_a_show_declares_its_own(self):
        TvWatch.objects.create(user=self.user, show=self.show, watched_date=timezone.now())
        note = self.last_note()

        self.assertEqual(self.hashtags(note), ["#TV", "#Watched"])

    def test_a_viewing_nobody_graded_claims_no_grade(self):
        Watched.objects.create(user=self.user, movie=self.movie, watched_date=timezone.now())

        self.assertNotIn("#Rated", self.hashtags(self.last_note()))

    def test_the_sentence_links_what_the_note_declares(self):
        Watched.objects.create(
            user=self.user, movie=self.movie, watched_date=timezone.now(), rating=3.0
        )
        note = self.last_note()

        for tag in note["tag"]:
            if tag["type"] != HASHTAG:
                continue
            self.assertIn(f'href="{tag["href"]}"', note["content"])
            self.assertIn(f'rel="tag">{tag["name"]}</a>', note["content"])

    def test_a_hashtag_is_addressed_on_this_server(self):
        Watched.objects.create(user=self.user, movie=self.movie, watched_date=timezone.now())
        first = next(tag for tag in self.last_note()["tag"] if tag["type"] == HASHTAG)

        self.assertEqual(first["href"], "https://example.com/tags/movie")

    def test_the_work_is_still_the_one_catalogue_entry(self):
        # A catalogue drops a note naming two works, and reads past everything
        # it does not know — which is what the hashtags are to it.
        Watched.objects.create(
            user=self.user, movie=self.movie, watched_date=timezone.now(), rating=2.0
        )
        note = self.last_note()

        catalogue = [tag for tag in note["tag"] if tag["type"] in CATALOGUE_TYPES]
        self.assertEqual(len(catalogue), 1)
        self.assertEqual(catalogue[0]["type"], "Movie")
