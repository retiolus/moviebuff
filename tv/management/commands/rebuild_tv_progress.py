"""Count every member's standing on every series again, from their episodes; idempotent."""

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand
from django.db import transaction

from tv.models import TvProgress, TvShow, TvWatch
from tv.services.progress import recompute_progress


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
            with transaction.atomic():
                recompute_progress(user, show)
                after = self._standings(user, show)
                if dry_run:
                    # Counted for real, then rolled back: the only way to say what would change.
                    transaction.set_rollback(True)
            if after == before:
                continue
            changed += 1
            self.stdout.write(f"  {user.username} · {show.title}: {self._said(before, after)}")
        done = "would change" if dry_run else "changed"
        self.stdout.write(self.style.SUCCESS(f"{changed} pair(s) {done}"))

    def _said(self, before, after):
        """The standings this pair goes from and to, in a line."""
        return f"{self._words(before) or '—'} -> {self._words(after) or '—'}"

    def _words(self, standings):
        return ", ".join(sorted(state for _pk, state in standings))

    def _pairs(self):
        """Every member and series with an episode viewing between them."""
        rows = (
            TvWatch.objects.filter(episode__isnull=False)
            # Ordering goes before the distinct: Django adds ordered columns to the select, so
            # every viewing came back as its own pair.
            .order_by()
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
            TvProgress.objects.live()
            .filter(user=user, show=show)
            .union(TvProgress.objects.live().filter(user=user, season__show=show))
            .values_list("pk", "state")
        )
