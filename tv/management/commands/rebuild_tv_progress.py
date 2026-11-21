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
                    # Counted for real, then rolled back — the only way to say
                    # what would change is to work it out, and saying nothing at
                    # all is what the flag used to do.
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
            # The ordering has to go before the distinct, not after: Django adds
            # the ordered columns to the select, and a viewing ordered by its own
            # date and id is distinct from every other one — so every viewing came
            # back as its own pair and the same series was recounted once per
            # episode somebody had seen of it.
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
