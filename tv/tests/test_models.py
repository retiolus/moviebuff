"""The constraints the TV schema leans on: exactly-one, ranges, uniqueness."""

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import TestCase
from django.utils import timezone

from fedi.models import FediRemoteActor
from moviebuff.viewings import SOURCE_JELLYFIN
from tv.models import (
    TVDB_AIRED,
    FediRemoteTvReview,
    TvEpisode,
    TvExternalId,
    TvSeason,
    TvShelf,
    TvShow,
    TvSourceNumbering,
    TvWatch,
)


def a_show(**overrides):
    fields = {"tmdb_id": 1399, "title": "Game of Thrones"}
    fields.update(overrides)
    return TvShow.objects.create(**fields)


def an_episode(show=None):
    # No tmdb_id by default: a test may build several episodes, and their shows
    # must not collide on the unique anchor.
    show = show or a_show(tmdb_id=None)
    season = TvSeason.objects.create(show=show, season_number=1)
    return TvEpisode.objects.create(season=season, episode_number=1)


class ExactlyOneSubjectTests(TestCase):
    """Every trio-of-FK table must name exactly one level, never zero or two."""

    def setUp(self):
        self.show = a_show()
        self.season = TvSeason.objects.create(show=self.show, season_number=1)

    def test_the_database_refuses_a_row_naming_no_level(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            TvExternalId.objects.create(provider="tvdb", value="121361")

    def test_the_database_refuses_a_row_naming_two_levels(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            TvExternalId.objects.create(
                show=self.show, season=self.season, provider="tvdb", value="121361"
            )

    def test_the_guard_reports_zero_or_two_before_the_database_does(self):
        with self.assertRaises(ValidationError):
            TvExternalId(provider="tvdb", value="x").clean()
        with self.assertRaises(ValidationError):
            TvExternalId(show=self.show, season=self.season, provider="tvdb", value="x").clean()

    def test_a_row_naming_one_level_is_accepted(self):
        row = TvExternalId.objects.create(show=self.show, provider="tvdb", value="1")
        self.assertEqual(row.subject, self.show)
        self.assertEqual(row.level, "show")


class IdentityUniquenessTests(TestCase):
    def test_two_shows_may_both_lack_a_tmdb_id(self):
        a_show(tmdb_id=None, title="One")
        a_show(tmdb_id=None, title="Two")
        self.assertEqual(TvShow.objects.filter(tmdb_id__isnull=True).count(), 2)

    def test_a_tmdb_id_cannot_be_shared(self):
        a_show(tmdb_id=42)
        with self.assertRaises(IntegrityError), transaction.atomic():
            a_show(tmdb_id=42, title="Impostor")

    def test_a_season_number_is_unique_within_its_show(self):
        show = a_show()
        TvSeason.objects.create(show=show, season_number=1)
        with self.assertRaises(IntegrityError), transaction.atomic():
            TvSeason.objects.create(show=show, season_number=1)

    def test_an_episode_number_is_unique_within_its_season(self):
        season = TvSeason.objects.create(show=a_show(), season_number=1)
        TvEpisode.objects.create(season=season, episode_number=1)
        with self.assertRaises(IntegrityError), transaction.atomic():
            TvEpisode.objects.create(season=season, episode_number=1)

    def test_an_external_id_names_one_subject_only(self):
        episode = an_episode()
        TvExternalId.objects.create(episode=episode, provider="tvdb_episode", value="9")
        other = an_episode()
        with self.assertRaises(IntegrityError), transaction.atomic():
            TvExternalId.objects.create(episode=other, provider="tvdb_episode", value="9")

    def test_an_episode_tmdb_id_cannot_be_shared(self):
        season = TvSeason.objects.create(show=a_show(), season_number=1)
        TvEpisode.objects.create(season=season, tmdb_episode_id=555, episode_number=1)
        with self.assertRaises(IntegrityError), transaction.atomic():
            TvEpisode.objects.create(season=season, tmdb_episode_id=555, episode_number=2)

    def test_two_episodes_may_both_lack_a_tmdb_episode_id(self):
        season = TvSeason.objects.create(show=a_show(), season_number=1)
        TvEpisode.objects.create(season=season, episode_number=1)
        TvEpisode.objects.create(season=season, episode_number=2)
        self.assertEqual(TvEpisode.objects.filter(tmdb_episode_id__isnull=True).count(), 2)


class ExternalIdAnchorTests(TestCase):
    """The canonical anchors must never be stored on the secondary-id table."""

    def test_a_canonical_provider_is_refused_by_the_database(self):
        show = a_show()
        for provider in ("tmdb", "tmdb_episode"):
            with self.assertRaises(IntegrityError), transaction.atomic():
                TvExternalId.objects.create(show=show, provider=provider, value="100")


class SourceNumberingTests(TestCase):
    def setUp(self):
        self.episode = an_episode()

    def test_an_episode_carries_one_numbering_per_scheme(self):
        TvSourceNumbering.objects.create(
            episode=self.episode, ordering_scheme=TVDB_AIRED, season_number=11, episode_number=3
        )
        with self.assertRaises(IntegrityError), transaction.atomic():
            TvSourceNumbering.objects.create(
                episode=self.episode, ordering_scheme=TVDB_AIRED, season_number=11, episode_number=4
            )

    def test_a_second_scheme_on_the_same_episode_is_accepted(self):
        TvSourceNumbering.objects.create(episode=self.episode, ordering_scheme=TVDB_AIRED)
        TvSourceNumbering.objects.create(episode=self.episode, ordering_scheme="tvdb_dvd")
        self.assertEqual(self.episode.source_numberings.count(), 2)


class ShelfTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("member", password="pass-for-tests")
        self.show = a_show()

    def test_a_member_keeps_one_current_row_per_subject(self):
        TvShelf.objects.create(user=self.user, show=self.show, state=TvShelf.WATCHING)
        with self.assertRaises(IntegrityError), transaction.atomic():
            TvShelf.objects.create(user=self.user, show=self.show, state=TvShelf.WATCHED)

    def test_two_members_may_shelve_the_same_subject(self):
        other = User.objects.create_user("other", password="pass-for-tests")
        TvShelf.objects.create(user=self.user, show=self.show, state=TvShelf.WATCHING)
        TvShelf.objects.create(user=other, show=self.show, state=TvShelf.WATCHLIST)
        self.assertEqual(TvShelf.objects.filter(show=self.show).count(), 2)

    def test_a_grade_outside_the_scale_is_refused(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            TvShelf.objects.create(
                user=self.user, show=self.show, state=TvShelf.WATCHED, rating=6.0
            )

    def test_one_current_row_holds_at_season_and_episode_level_too(self):
        season = TvSeason.objects.create(show=self.show, season_number=1)
        episode = TvEpisode.objects.create(season=season, episode_number=1)
        TvShelf.objects.create(user=self.user, season=season, state=TvShelf.WATCHING)
        with self.assertRaises(IntegrityError), transaction.atomic():
            TvShelf.objects.create(user=self.user, season=season, state=TvShelf.WATCHED)
        TvShelf.objects.create(user=self.user, episode=episode, state=TvShelf.WATCHED)
        with self.assertRaises(IntegrityError), transaction.atomic():
            TvShelf.objects.create(user=self.user, episode=episode, state=TvShelf.DROPPED)

    def test_a_member_may_shelve_a_show_a_season_and_an_episode_at_once(self):
        season = TvSeason.objects.create(show=self.show, season_number=1)
        episode = TvEpisode.objects.create(season=season, episode_number=1)
        TvShelf.objects.create(user=self.user, show=self.show, state=TvShelf.WATCHED)
        season_shelf = TvShelf.objects.create(user=self.user, season=season, state=TvShelf.WATCHING)
        TvShelf.objects.create(user=self.user, episode=episode, state=TvShelf.WATCHED)
        self.assertEqual(TvShelf.objects.filter(user=self.user).count(), 3)
        self.assertEqual(season_shelf.level, "season")
        self.assertEqual(season_shelf.subject, season)


class WatchIdempotencyTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("member", password="pass-for-tests")
        self.episode = an_episode()

    def test_a_manual_rewatch_is_free_to_repeat(self):
        for _ in range(2):
            TvWatch.objects.create(
                user=self.user, episode=self.episode, watched_date=timezone.now()
            )
        self.assertEqual(TvWatch.objects.count(), 2)

    def test_replaying_a_provider_event_is_refused(self):
        TvWatch.objects.create(
            user=self.user,
            episode=self.episode,
            watched_date=timezone.now(),
            source=SOURCE_JELLYFIN,
            source_ref="evt-1",
        )
        with self.assertRaises(IntegrityError), transaction.atomic():
            TvWatch.objects.create(
                user=self.user,
                episode=self.episode,
                watched_date=timezone.now(),
                source=SOURCE_JELLYFIN,
                source_ref="evt-1",
            )

    def test_the_same_ref_from_two_sources_is_two_viewings(self):
        for source in (SOURCE_JELLYFIN, "trakt"):
            TvWatch.objects.create(
                user=self.user,
                episode=self.episode,
                watched_date=timezone.now(),
                source=source,
                source_ref="evt-1",
            )
        self.assertEqual(TvWatch.objects.count(), 2)


class RemoteReviewTests(TestCase):
    def a_remote_actor(self, name):
        return FediRemoteActor.objects.create(
            id=f"https://peer.example/users/{name}", username=name, host="peer.example"
        )

    def test_a_remote_review_also_names_exactly_one_subject(self):
        with self.assertRaises(ValidationError):
            FediRemoteTvReview(ap_id="https://peer.example/n/1").clean()

    def test_a_persisted_remote_mark_round_trips_its_watch_state(self):
        show = a_show()
        FediRemoteTvReview.objects.create(
            ap_id="https://peer.example/n/1",
            remote_actor=self.a_remote_actor("x"),
            show=show,
            watch_state="complete",
            rating=4.0,
        )
        stored = FediRemoteTvReview.objects.get(ap_id="https://peer.example/n/1")
        self.assertEqual(stored.watch_state, "complete")
        self.assertEqual(stored.level, "show")
        self.assertEqual(stored.subject, show)

    def test_a_persisted_remote_mark_grade_must_sit_in_range(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            FediRemoteTvReview.objects.create(
                ap_id="https://peer.example/n/2",
                remote_actor=self.a_remote_actor("y"),
                show=a_show(),
                rating=9.0,
            )
