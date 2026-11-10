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
    TvProgress,
    TvSeason,
    TvShow,
    TvSourceNumbering,
    TvWatch,
    TvWatchlist,
    container_field,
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

    @classmethod
    def setUpTestData(cls):
        cls.show = a_show()
        cls.season = TvSeason.objects.create(show=cls.show, season_number=1)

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
    @classmethod
    def setUpTestData(cls):
        cls.episode = an_episode()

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


class WatchlistTests(TestCase):
    """The intention axis: one standing per member and subject, never a log."""

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user("member", password="pass-for-tests")
        cls.show = a_show()
        cls.season = TvSeason.objects.create(show=cls.show, season_number=1)

    def test_a_member_keeps_one_watchlist_row_per_show(self):
        # An intention is a standing, not an event: setting the same series aside
        # twice says one thing twice, and must never leave two rows to read back.
        TvWatchlist.objects.create(user=self.user, show=self.show)
        with self.assertRaises(IntegrityError), transaction.atomic():
            TvWatchlist.objects.create(user=self.user, show=self.show)

    def test_a_member_keeps_one_watchlist_row_per_season(self):
        TvWatchlist.objects.create(user=self.user, season=self.season)
        with self.assertRaises(IntegrityError), transaction.atomic():
            TvWatchlist.objects.create(user=self.user, season=self.season)

    def test_two_members_may_list_the_same_subject(self):
        other = User.objects.create_user("other", password="pass-for-tests")
        TvWatchlist.objects.create(user=self.user, show=self.show)
        TvWatchlist.objects.create(user=other, show=self.show)
        self.assertEqual(TvWatchlist.objects.filter(show=self.show).count(), 2)

    def test_a_member_may_list_a_show_and_one_of_its_seasons_at_once(self):
        TvWatchlist.objects.create(user=self.user, show=self.show)
        entry = TvWatchlist.objects.create(user=self.user, season=self.season)
        self.assertEqual(TvWatchlist.objects.filter(user=self.user).count(), 2)
        self.assertEqual(entry.level, "season")
        self.assertEqual(entry.subject, self.season)


class ProgressTests(TestCase):
    """The fact axis: how far one member got through one container, once."""

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user("member", password="pass-for-tests")
        cls.show = a_show()
        cls.season = TvSeason.objects.create(show=cls.show, season_number=1)

    def test_a_member_keeps_one_progress_row_per_show(self):
        TvProgress.objects.create(user=self.user, show=self.show, state=TvProgress.WATCHING)
        with self.assertRaises(IntegrityError), transaction.atomic():
            TvProgress.objects.create(user=self.user, show=self.show, state=TvProgress.WATCHED)

    def test_a_member_keeps_one_progress_row_per_season(self):
        TvProgress.objects.create(user=self.user, season=self.season, state=TvProgress.WATCHING)
        with self.assertRaises(IntegrityError), transaction.atomic():
            TvProgress.objects.create(user=self.user, season=self.season, state=TvProgress.WATCHED)

    def test_two_members_may_be_at_different_points_in_the_same_subject(self):
        other = User.objects.create_user("other", password="pass-for-tests")
        TvProgress.objects.create(user=self.user, show=self.show, state=TvProgress.WATCHING)
        TvProgress.objects.create(user=other, show=self.show, state=TvProgress.DROPPED)
        self.assertEqual(TvProgress.objects.filter(show=self.show).count(), 2)

    def test_a_member_may_have_a_show_and_one_of_its_seasons_at_once(self):
        TvProgress.objects.create(user=self.user, show=self.show, state=TvProgress.WATCHED)
        entry = TvProgress.objects.create(
            user=self.user, season=self.season, state=TvProgress.WATCHING
        )
        self.assertEqual(TvProgress.objects.filter(user=self.user).count(), 2)
        self.assertEqual(entry.level, "season")
        self.assertEqual(entry.subject, self.season)

    def test_the_progress_states_no_longer_include_an_intention(self):
        # ``watchlist`` was a state of this column, which is what made a wish and
        # a fact mutually exclusive. It moved out to TvWatchlist; it must not
        # come back here, or the two axes collapse into one again.
        self.assertNotIn("watchlist", dict(TvProgress.STATE_CHOICES))
        self.assertEqual(
            sorted(state for state, _ in TvProgress.STATE_CHOICES),
            ["dropped", "watched", "watching"],
        )


class TwoAxesTests(TestCase):
    """An intention and a fact are independent: both may stand at the same time."""

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user("member", password="pass-for-tests")
        cls.show = a_show()

    def test_a_watched_series_may_also_sit_on_the_watchlist(self):
        # The single shelf column could not hold both, so putting a finished
        # series back on the list to rewatch it overwrote the fact that it had
        # been watched. Two tables, two rows, and neither one erases the other.
        TvProgress.objects.create(user=self.user, show=self.show, state=TvProgress.WATCHED)
        TvWatchlist.objects.create(user=self.user, show=self.show)
        self.assertEqual(TvProgress.objects.filter(user=self.user, show=self.show).count(), 1)
        self.assertEqual(TvWatchlist.objects.filter(user=self.user, show=self.show).count(), 1)


class ContainerOnlyTests(TestCase):
    """Both axes name exactly one container — a show or a season, never an episode."""

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user("member", password="pass-for-tests")
        cls.show = a_show()
        cls.season = TvSeason.objects.create(show=cls.show, season_number=1)

    def test_the_database_refuses_a_watchlist_row_naming_no_container(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            TvWatchlist.objects.create(user=self.user)

    def test_the_database_refuses_a_watchlist_row_naming_two_containers(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            TvWatchlist.objects.create(user=self.user, show=self.show, season=self.season)

    def test_the_database_refuses_a_progress_row_naming_no_container(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            TvProgress.objects.create(user=self.user, state=TvProgress.WATCHING)

    def test_the_database_refuses_a_progress_row_naming_two_containers(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            TvProgress.objects.create(
                user=self.user, show=self.show, season=self.season, state=TvProgress.WATCHING
            )

    def test_the_guard_reports_zero_or_two_before_the_database_does(self):
        with self.assertRaises(ValidationError):
            TvWatchlist(user=self.user).clean()
        with self.assertRaises(ValidationError):
            TvProgress(user=self.user, show=self.show, season=self.season).clean()

    def test_neither_axis_offers_an_episode_anywhere_to_sit(self):
        # The one-table shelf let an episode be filed; nothing could read such a
        # row back, and the viewing under it already said it had been seen. The
        # column is gone, and ``container_field`` is where the rule is stated
        # once for every writer and reader that goes looking for a column.
        episode = TvEpisode.objects.create(season=self.season, episode_number=1)
        for model in (TvWatchlist, TvProgress):
            self.assertNotIn("episode", {field.name for field in model._meta.get_fields()})
        with self.assertRaises(TypeError):
            container_field(episode)


class WatchIdempotencyTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user("member", password="pass-for-tests")
        cls.episode = an_episode()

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


class WatchGradeTests(TestCase):
    """A grade is said about a viewing, and only within the published scale.

    The range used to be pinned on the shelf, which carried a rating column no
    code path ever wrote. The column is gone; the rule it stood for belongs where
    a grade is actually said, which is the viewing.
    """

    def test_a_grade_outside_the_scale_is_refused(self):
        user = User.objects.create_user("member", password="pass-for-tests")
        with self.assertRaises(IntegrityError), transaction.atomic():
            TvWatch.objects.create(
                user=user, episode=an_episode(), watched_date=timezone.now(), rating=6.0
            )


class RemoteReviewTests(TestCase):
    def a_remote_actor(self, name):
        return FediRemoteActor.objects.create(
            id=f"https://peer.example/users/{name}", username=name, host="peer.example"
        )

    def test_a_remote_review_also_names_exactly_one_subject(self):
        with self.assertRaises(ValidationError):
            FediRemoteTvReview(ap_id="https://peer.example/n/1").clean()

    def test_a_persisted_remote_entry_round_trips_its_watch_state(self):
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

    def test_a_persisted_remote_entry_grade_must_sit_in_range(self):
        with self.assertRaises(IntegrityError), transaction.atomic():
            FediRemoteTvReview.objects.create(
                ap_id="https://peer.example/n/2",
                remote_actor=self.a_remote_actor("y"),
                show=a_show(),
                rating=9.0,
            )
