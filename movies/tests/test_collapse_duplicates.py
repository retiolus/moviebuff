"""What the merge in ``movies.0020`` keeps, moves and drops.

The one migration in this project that deletes rows, so it is exercised rather
than trusted: it runs once against a database nobody can inspect afterwards.
"""

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase

BEFORE = [("movies", "0019_movie_genres")]
AFTER = [("movies", "0021_alter_movie_tmdb_id_movieexternalid")]


class CollapseDuplicateTmdbIdsTests(TransactionTestCase):
    def setUp(self):
        executor = MigrationExecutor(connection)
        executor.migrate(BEFORE)
        executor.loader.build_graph()
        self.old_apps = executor.loader.project_state(BEFORE).apps

    def tearDown(self):
        # Leave the database where every other test expects to find it.
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(AFTER)

    def run_migration(self):
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(AFTER)
        return executor.loader.project_state(AFTER).apps

    def make_user(self, name):
        User = self.old_apps.get_model("auth", "User")
        return User.objects.create(username=name)

    def test_the_oldest_row_survives_and_carries_the_marks(self):
        Movie = self.old_apps.get_model("movies", "Movie")
        Watched = self.old_apps.get_model("movies", "Watched")
        kept = Movie.objects.create(tmdb_id=550, title="Fight Club")
        merged = Movie.objects.create(tmdb_id=550, title="Fight Club (dup)")
        user = self.make_user("ana")
        Watched.objects.create(user=user, movie=merged, watched_date="2026-01-01T00:00:00Z")

        apps = self.run_migration()
        Movie = apps.get_model("movies", "Movie")
        Watched = apps.get_model("movies", "Watched")

        self.assertEqual(Movie.objects.filter(tmdb_id=550).count(), 1)
        self.assertEqual(Movie.objects.get(tmdb_id=550).pk, kept.pk)
        self.assertEqual(Watched.objects.get().movie_id, kept.pk)

    def test_two_viewings_of_a_merged_film_both_survive(self):
        # A rewatch is another row, and merging two catalogue entries must not
        # decide that one of the viewings never happened.
        Movie = self.old_apps.get_model("movies", "Movie")
        Watched = self.old_apps.get_model("movies", "Watched")
        kept = Movie.objects.create(tmdb_id=550, title="Fight Club")
        merged = Movie.objects.create(tmdb_id=550, title="Fight Club (dup)")
        user = self.make_user("ana")
        Watched.objects.create(user=user, movie=kept, watched_date="2026-01-01T00:00:00Z")
        Watched.objects.create(user=user, movie=merged, watched_date="2026-02-01T00:00:00Z")

        apps = self.run_migration()
        Watched = apps.get_model("movies", "Watched")
        self.assertEqual(Watched.objects.filter(movie_id=kept.pk).count(), 2)

    def test_a_film_listed_on_both_rows_is_left_on_the_list_once(self):
        Movie = self.old_apps.get_model("movies", "Movie")
        Watchlist = self.old_apps.get_model("movies", "Watchlist")
        kept = Movie.objects.create(tmdb_id=550, title="Fight Club")
        merged = Movie.objects.create(tmdb_id=550, title="Fight Club (dup)")
        user = self.make_user("ana")
        Watchlist.objects.create(user=user, movie=kept)
        Watchlist.objects.create(user=user, movie=merged)

        apps = self.run_migration()
        Watchlist = apps.get_model("movies", "Watchlist")
        self.assertEqual(Watchlist.objects.filter(user_id=user.pk).count(), 1)

    def test_two_members_keep_their_own_watchlist_row(self):
        Movie = self.old_apps.get_model("movies", "Movie")
        Watchlist = self.old_apps.get_model("movies", "Watchlist")
        kept = Movie.objects.create(tmdb_id=550, title="Fight Club")
        merged = Movie.objects.create(tmdb_id=550, title="Fight Club (dup)")
        Watchlist.objects.create(user=self.make_user("ana"), movie=kept)
        Watchlist.objects.create(user=self.make_user("bo"), movie=merged)

        apps = self.run_migration()
        Watchlist = apps.get_model("movies", "Watchlist")
        self.assertEqual(Watchlist.objects.count(), 2)

    def test_the_addresses_peers_use_all_come_across(self):
        # An address is unique across the table, so a peer that reached the film
        # through the merged row has to keep reaching it through the survivor.
        Movie = self.old_apps.get_model("movies", "Movie")
        MovieAlias = self.old_apps.get_model("movies", "MovieAlias")
        kept = Movie.objects.create(tmdb_id=550, title="Fight Club")
        merged = Movie.objects.create(tmdb_id=550, title="Fight Club (dup)")
        MovieAlias.objects.create(movie=kept, url="https://peer.example/movies/1")
        MovieAlias.objects.create(movie=merged, url="https://other.example/movies/9")

        apps = self.run_migration()
        MovieAlias = apps.get_model("movies", "MovieAlias")
        self.assertEqual(MovieAlias.objects.count(), 2)
        self.assertTrue(all(a.movie_id == kept.pk for a in MovieAlias.objects.all()))

    def test_films_without_a_tmdb_id_are_never_merged(self):
        Movie = self.old_apps.get_model("movies", "Movie")
        Movie.objects.create(tmdb_id=None, title="Unnumbered")
        Movie.objects.create(tmdb_id=None, title="Also unnumbered")

        apps = self.run_migration()
        Movie = apps.get_model("movies", "Movie")
        self.assertEqual(Movie.objects.filter(tmdb_id=None).count(), 2)

    def test_a_database_without_duplicates_is_left_alone(self):
        Movie = self.old_apps.get_model("movies", "Movie")
        Movie.objects.create(tmdb_id=550, title="Fight Club")
        Movie.objects.create(tmdb_id=129, title="Spirited Away")

        apps = self.run_migration()
        Movie = apps.get_model("movies", "Movie")
        self.assertEqual(Movie.objects.count(), 2)
