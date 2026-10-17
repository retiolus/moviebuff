from django.core.management.base import BaseCommand, CommandParser
from django.db.models import Count, Q

from fedi.models import FediRemoteState


class Command(BaseCommand):
    help = "Display refresh statistics"

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--by-host", action="store_true", help="Group stats by host")

    def handle(self, *args, **opts):
        if opts.get("by_host"):
            qs = (
                FediRemoteState.objects.values("host")
                .annotate(
                    total=Count("id"),
                    errors=Count("id", filter=Q(error_count__gt=0)),
                )
                .order_by("-total")[:20]
            )
            for row in qs:
                host = row["host"] or "(none)"
                total = row["total"]
                error_rate = row["errors"] / total if total else 0
                self.stdout.write(f"{host}: states={total} error_rate={error_rate:.2%}")
        else:
            total = FediRemoteState.objects.count()
            errors = FediRemoteState.objects.filter(error_count__gt=0).count()
            self.stdout.write(f"Total states={total} errors={errors}")
