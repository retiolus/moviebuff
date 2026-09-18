"""A hashtag is a link in the sentence, and the ``tag`` array is for the work.

The words a mark ends on are anchors in ``content``: that is what a reader sees
and what a reader clicks, and it is all the sentence ever owed them. What the
``tag`` array carries is the work, and only the work — a catalogue counts the
catalogue-typed entries it finds there and drops a note that names more than one,
so nothing else is declared beside it.

The two halves are therefore different promises, and these tests hold both: the
sentence links every word it ends on, and the array names one work and nothing
else.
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

    def linked(self, note: dict) -> list[str]:
        """Return the words the sentence itself ends on, read back out of it."""
        return [
            word
            for word in ("#Movie", "#TV", "#Watched", "#Rated")
            if f'rel="tag">{word}</a>' in note["content"]
        ]

    def test_a_viewing_ends_its_sentence_on_the_words_it_is_about(self):
        Watched.objects.create(
            user=self.user, movie=self.movie, watched_date=timezone.now(), rating=4.0
        )
        note = self.last_note()

        self.assertEqual(self.linked(note), ["#Movie", "#Watched", "#Rated"])

    def test_a_show_ends_on_its_own(self):
        TvWatch.objects.create(user=self.user, show=self.show, watched_date=timezone.now())
        note = self.last_note()

        self.assertEqual(self.linked(note), ["#TV", "#Watched"])

    def test_a_viewing_nobody_graded_claims_no_grade(self):
        Watched.objects.create(user=self.user, movie=self.movie, watched_date=timezone.now())

        self.assertNotIn("#Rated", self.linked(self.last_note()))

    def test_a_hashtag_is_addressed_on_this_server(self):
        Watched.objects.create(user=self.user, movie=self.movie, watched_date=timezone.now())

        self.assertIn('href="https://example.com/tags/movie"', self.last_note()["content"])

    def test_no_word_is_declared_beside_the_work(self):
        # The array is not where the words live. A catalogue reads past what it
        # does not know, but it counts what it does, and a note is cheaper to
        # keep honest than to argue with: the work goes there alone.
        Watched.objects.create(
            user=self.user, movie=self.movie, watched_date=timezone.now(), rating=4.0
        )
        self.assertEqual(self.hashtags(self.last_note()), [])

        TvWatch.objects.create(user=self.user, show=self.show, watched_date=timezone.now())
        self.assertEqual(self.hashtags(self.last_note()), [])

    def test_the_work_is_the_one_catalogue_entry(self):
        # A catalogue drops a note naming two works, so the array names one.
        Watched.objects.create(
            user=self.user, movie=self.movie, watched_date=timezone.now(), rating=2.0
        )
        note = self.last_note()

        catalogue = [tag for tag in note["tag"] if tag["type"] in CATALOGUE_TYPES]
        self.assertEqual(len(catalogue), 1)
        self.assertEqual(catalogue[0]["type"], "Movie")
        self.assertEqual(note["tag"], catalogue)
