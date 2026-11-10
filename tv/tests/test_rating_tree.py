"""A grade for a series is the mean of its seasons, not of all its episodes.

Every figure a page shows is one measurement of a population: each grader's own
grade for the subject, averaged over the graders who have one. What makes a series
unlike a film is that somebody may never have graded the series itself and still
have said plenty about it, so their grade for it is worked out from what they said
underneath — and the shape of that working is what this module pins.

Two rules do all the work. A direct grade is never averaged away by the grades
below it. And a level nobody graded is the mean of the levels **directly** under
it, so a twenty-four-episode season does not outvote a six-episode one in what
somebody thinks of the show.
"""

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from fedi.models import FediRemoteActor
from tv.models import FediRemoteTvReview, TvEpisode, TvSeason, TvShow, TvWatch
from tv.selectors import member_rating, member_ratings, remote_rating

NOW = timezone.now()
EARLIER = NOW - timedelta(days=30)


class TreeShapeTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("alice", password="pwd")
        cls.show = TvShow.objects.create(tmdb_id=1, title="Show")

    def setUp(self):
        self.short = self._season(1, 1)
        self.long = self._season(2, 9)

    def _season(self, number, held):
        season = TvSeason.objects.create(show=self.show, season_number=number)
        for n in range(1, held + 1):
            TvEpisode.objects.create(season=season, episode_number=n)
        return season

    def grade(self, subject, rating, *, user=None, when=NOW):
        field = (
            "episode"
            if isinstance(subject, TvEpisode)
            else "season"
            if isinstance(subject, TvSeason)
            else "show"
        )
        return TvWatch.objects.create(
            user=user or self.user, watched_date=when, rating=rating, **{field: subject}
        )

    def test_a_series_is_the_mean_of_its_seasons_not_of_its_episodes(self):
        # One episode at 5 in a one-episode season, nine at 1 in a nine-episode
        # one. Pooling every episode gives 1.4 and lets the long season shout the
        # short one down; the seasons weigh alike, so it is 3.0.
        self.grade(self.short.episodes.get(), 5.0)
        for episode in self.long.episodes.all():
            self.grade(episode, 1.0)
        value, graders = member_rating(self.show)
        self.assertEqual(graders, 1)
        self.assertAlmostEqual(value, 3.0)

    def test_a_season_is_the_mean_of_its_episodes(self):
        episodes = list(self.long.episodes.order_by("episode_number"))
        self.grade(episodes[0], 5.0)
        self.grade(episodes[1], 2.0)
        value, _ = member_rating(self.long)
        self.assertAlmostEqual(value, 3.5)

    def test_a_grade_on_the_series_settles_it(self):
        self.grade(self.show, 2.0)
        for episode in self.long.episodes.all():
            self.grade(episode, 5.0)
        value, _ = member_rating(self.show)
        self.assertAlmostEqual(value, 2.0)

    def test_a_grade_on_a_season_settles_that_season_within_the_series(self):
        # The series was never graded, so it is the mean of its two seasons: the
        # short one through its only episode, the long one through what was said
        # of the season itself, whatever its episodes came to.
        self.grade(self.short.episodes.get(), 4.0)
        self.grade(self.long, 2.0)
        for episode in self.long.episodes.all():
            self.grade(episode, 5.0)
        value, _ = member_rating(self.show)
        self.assertAlmostEqual(value, 3.0)

    def test_a_season_nobody_touched_is_not_counted_as_a_zero(self):
        self.grade(self.short.episodes.get(), 4.0)
        value, _ = member_rating(self.show)
        self.assertAlmostEqual(value, 4.0)

    def test_an_episode_is_the_leaf_and_folds_nothing(self):
        episode = self.long.episodes.order_by("episode_number").first()
        self.grade(episode, 4.5)
        self.assertEqual(member_rating(episode), (4.5, 1))


class OneGraderOneVoteTests(TestCase):
    """Somebody who graded forty episodes counts once, not forty times."""

    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.a = User.objects.create_user("a", password="pwd")
        cls.b = User.objects.create_user("b", password="pwd")
        cls.show = TvShow.objects.create(tmdb_id=2, title="Show")
        cls.season = TvSeason.objects.create(show=cls.show, season_number=1)
        cls.episodes = [
            TvEpisode.objects.create(season=cls.season, episode_number=n) for n in range(1, 5)
        ]

    def watch(self, user, subject, rating, when=NOW):
        field = "episode" if isinstance(subject, TvEpisode) else "season"
        TvWatch.objects.create(user=user, watched_date=when, rating=rating, **{field: subject})

    def test_a_member_who_graded_every_episode_counts_once(self):
        for episode in self.episodes:
            self.watch(self.a, episode, 1.0)
        self.watch(self.b, self.season, 5.0)
        value, graders = member_rating(self.season)
        self.assertEqual(graders, 2)
        self.assertAlmostEqual(value, 3.0)

    def test_only_a_member_s_most_recent_grade_of_a_thing_counts(self):
        self.watch(self.a, self.season, 1.0, when=EARLIER)
        self.watch(self.a, self.season, 5.0, when=NOW)
        value, graders = member_rating(self.season)
        self.assertEqual(graders, 1)
        self.assertAlmostEqual(value, 5.0)


class PeersAreFoldedTheSameWayTests(TestCase):
    """The Fediverse line is the same statistic taken of another population."""

    @classmethod
    def setUpTestData(cls):
        cls.show = TvShow.objects.create(tmdb_id=3, title="Show")
        cls.short = TvSeason.objects.create(show=cls.show, season_number=1)
        cls.long = TvSeason.objects.create(show=cls.show, season_number=2)
        cls.one = TvEpisode.objects.create(season=cls.short, episode_number=1)
        cls.many = [
            TvEpisode.objects.create(season=cls.long, episode_number=n) for n in range(1, 10)
        ]
        cls.actor = FediRemoteActor.objects.create(
            id="https://eggplant.place/users/jonas", username="jonas", host="eggplant.place"
        )

    def grade(self, subject, rating, ap_id, *, published=NOW):
        field = "episode" if isinstance(subject, TvEpisode) else "season"
        FediRemoteTvReview.objects.create(
            audience="public",
            ap_id=ap_id,
            remote_actor=self.actor,
            rating=rating,
            published=published,
            **{field: subject},
        )

    def test_a_peer_s_grade_for_a_series_is_the_mean_of_their_seasons(self):
        self.grade(self.one, 5.0, "https://eggplant.place/n/1")
        for i, episode in enumerate(self.many):
            self.grade(episode, 1.0, f"https://eggplant.place/n/long-{i}")
        value, accounts = remote_rating(self.show)
        self.assertEqual(accounts, 1)
        self.assertAlmostEqual(value, 3.0)

    def test_what_a_peer_said_of_a_season_outranks_its_episodes(self):
        self.grade(self.long, 2.0, "https://eggplant.place/n/season")
        for i, episode in enumerate(self.many):
            self.grade(episode, 5.0, f"https://eggplant.place/n/ep-{i}")
        value, _ = remote_rating(self.long)
        self.assertAlmostEqual(value, 2.0)


class ShelfGridReadsTheSameTreeTests(TestCase):
    """A shelf card and a series page must not disagree about the same grade."""

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("alice", password="pwd")
        cls.show = TvShow.objects.create(tmdb_id=4, title="Show")
        cls.short = TvSeason.objects.create(show=cls.show, season_number=1)
        cls.long = TvSeason.objects.create(show=cls.show, season_number=2)
        TvEpisode.objects.create(season=cls.short, episode_number=1)
        for n in range(1, 10):
            TvEpisode.objects.create(season=cls.long, episode_number=n)

    def test_the_card_and_the_page_agree(self):
        TvWatch.objects.create(
            user=self.user,
            episode=self.short.episodes.get(),
            watched_date=NOW,
            rating=5.0,
        )
        for episode in self.long.episodes.all():
            TvWatch.objects.create(user=self.user, episode=episode, watched_date=NOW, rating=1.0)
        on_the_page, _ = member_rating(self.show)
        on_the_card = member_ratings(self.user, [self.show.id])[self.show.id]
        self.assertAlmostEqual(on_the_card, on_the_page)
        self.assertAlmostEqual(on_the_card, 3.0)

    def test_a_show_nobody_graded_is_absent_rather_than_zero(self):
        self.assertEqual(member_ratings(self.user, [self.show.id]), {})


class YourRatingIsTheSameFoldTests(TestCase):
    """The three places a grade is shown must agree about the same member.

    The card's "Your rating" read the viewing on the subject itself, so somebody
    who had graded every episode of a series was told they had not rated it —
    while the poster card on their own shelf, and the public figure in the panel
    beside it, both said 4.0.
    """

    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_user("alice", password="pwd")
        cls.show = TvShow.objects.create(tmdb_id=7, title="Show")
        cls.season = TvSeason.objects.create(show=cls.show, season_number=1, episode_count=3)
        for n in (1, 2, 3):
            episode = TvEpisode.objects.create(season=cls.season, episode_number=n)
            TvWatch.objects.create(user=cls.user, episode=episode, watched_date=NOW, rating=4.0)

    def test_the_card_the_shelf_and_the_panel_agree(self):
        from tv.selectors import own_rating

        mine = own_rating(self.user, self.show)
        self.assertAlmostEqual(mine, 4.0)
        self.assertAlmostEqual(member_ratings(self.user, [self.show.id])[self.show.id], mine)
        self.assertAlmostEqual(member_rating(self.show)[0], mine)

    def test_a_season_reads_its_own_episodes(self):
        from tv.selectors import own_rating

        self.assertAlmostEqual(own_rating(self.user, self.season), 4.0)

    def test_somebody_who_graded_nothing_has_no_grade(self):
        from tv.selectors import own_rating

        other = get_user_model().objects.create_user("bob", password="pwd")
        self.assertIsNone(own_rating(other, self.show))


class APeersCardAndPageAgreeTests(TestCase):
    """A peer's shelf card is the same fold as the series page beside it.

    The shelf read whichever grade had arrived last, and every TV note names its
    show whatever level it is about — so a peer who graded a series 2 and then one
    of its episodes 5 had a card reading 5 next to a page reading 2.
    """

    @classmethod
    def setUpTestData(cls):
        cls.show = TvShow.objects.create(tmdb_id=8, title="Show")
        cls.season = TvSeason.objects.create(show=cls.show, season_number=1)
        cls.episode = TvEpisode.objects.create(season=cls.season, episode_number=1)
        cls.actor = FediRemoteActor.objects.create(
            id="https://eggplant.place/users/jonas", username="jonas", host="eggplant.place"
        )

    def grade(self, subject, rating, ap_id, *, published=NOW):
        field = (
            "episode"
            if isinstance(subject, TvEpisode)
            else "season"
            if isinstance(subject, TvSeason)
            else "show"
        )
        FediRemoteTvReview.objects.create(
            audience="public",
            ap_id=ap_id,
            remote_actor=self.actor,
            rating=rating,
            published=published,
            **{field: subject},
        )

    def test_what_they_said_of_the_series_settles_their_card(self):
        from tv.selectors import remote_ratings

        self.grade(self.show, 2.0, "https://eggplant.place/n/show", published=EARLIER)
        self.grade(self.episode, 5.0, "https://eggplant.place/n/ep")

        folded = remote_ratings(self.actor, [self.show.id])
        self.assertAlmostEqual(folded[self.show.id], 2.0)
        self.assertAlmostEqual(remote_rating(self.show)[0], folded[self.show.id])

    def test_a_series_they_only_graded_through_episodes(self):
        from tv.selectors import remote_ratings

        self.grade(self.episode, 4.0, "https://eggplant.place/n/ep")
        self.assertAlmostEqual(remote_ratings(self.actor, [self.show.id])[self.show.id], 4.0)
