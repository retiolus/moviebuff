"""Bring the dates a release calendar reads up to date.

One request per film and up to three per series, so it is slow by construction
and made to be interrupted: what was asked about is stamped as it goes, and
running it again carries on with whatever is due next. A title TMDB will not
answer for is left unstamped and picked up on the following run rather than
written off.

Nothing schedules this. Without a cron of the operator's own, a calendar is only
as fresh as what the page queues behind whoever opened it.
"""

from __future__ import annotations

import json

from django.core.management.base import BaseCommand, CommandParser

from moviebuff.calendar_freshness import due_films, due_shows, warm


class Command(BaseCommand):
    help = "Ask TMDB about the release dates and announced episodes that are due"

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "--limit",
            type=int,
            default=50,
            help="Stop after this many titles. Keeps one run's cost bounded.",
        )
        parser.add_argument(
            "--user",
            default="",
            help="Only what is on this member's shelves, by username.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Say what is due and ask TMDB nothing.",
        )

    def handle(self, *args, **opts):
        user = self._member(opts["user"])
        limit = opts["limit"]
        if opts["dry_run"]:
            films = due_films(limit, user=user)
            shows = due_shows(limit - len(films), user=user)
            self.stdout.write(json.dumps({"films": len(films), "shows": len(shows)}))
            for row in (*films, *shows):
                self.stdout.write(f"  {row.title}")
            return
        self.stdout.write(json.dumps(warm(limit=limit, user=user)))

    def _member(self, username):
        """The member whose shelves to walk, or ``None`` for everybody's."""
        if not username:
            return None
        from django.contrib.auth import get_user_model

        user = get_user_model().objects.filter(username=username).first()
        if user is None:
            raise SystemExit(f"No member called {username}")
        return user
