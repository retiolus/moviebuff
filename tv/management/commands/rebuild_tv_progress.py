"""Count every member's standing on every series again, from their episodes.

Where a member stands used to be typed and stored; it is counted now, and the
count runs after each write that moves an episode. Viewings written before that
— an import, a tick from an older release — left no standing behind, and a shelf
that reads the column alone cannot see them. This walks what is already there and
writes what the rules say.

Safe to run at any time and safe to run twice: it writes only where the answer
differs from what is stored, and it never touches a standing a member typed
unless the episodes underneath now say something a count is allowed to say.
"""

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand

from tv.models import TvProgress, TvShow, TvWatch
from tv.services import recompute_progress


class Command(BaseCommand):
    help = "Recount every member's standing on every series from their episode viewings."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Say what would change without writing anything.",
        )

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        pairs = self._pairs()
        self.stdout.write(f"{len(pairs)} member/series pair(s) to recount")
        changed = 0
        for user, show in pairs:
            before = self._standings(user, show)
            if dry_run:
                continue
            for season in show.seasons.all():
                recompute_progress(user, season)
            recompute_progress(user, show)
            if self._standings(user, show) != before:
                changed += 1
        if dry_run:
            self.stdout.write("dry run: nothing written")
            return
        self.stdout.write(self.style.SUCCESS(f"{changed} pair(s) changed"))

    def _pairs(self):
        """Every member and series with an episode viewing between them."""
        rows = (
            TvWatch.objects.filter(episode__isnull=False)
            .values_list("user_id", "episode__season__show_id")
            .distinct()
        )
        users = get_user_model().objects.in_bulk({user for user, _show in rows})
        shows = TvShow.objects.in_bulk({show for _user, show in rows})
        return [
            (users[user], shows[show]) for user, show in rows if user in users and show in shows
        ]

    def _standings(self, user, show):
        return set(
            TvProgress.objects.filter(user=user)
            .filter(show=show)
            .union(TvProgress.objects.filter(user=user, season__show=show))
            .values_list("pk", "state")
        )
