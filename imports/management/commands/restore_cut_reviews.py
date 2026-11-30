"""Give back the reviews an import cut at 500 or 2,000 characters, or left in Letterboxd's HTML."""

from django.core.management.base import BaseCommand

from imports.writing.reviews import restore_cut_reviews


class Command(BaseCommand):
    help = "Rewrite imported reviews left cut short or in HTML, untouched since, sending nothing"

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run", action="store_true", help="Count them without writing anything"
        )

    def handle(self, *args, **opts):
        count = restore_cut_reviews(dry_run=opts["dry_run"])
        if opts["dry_run"]:
            self.stdout.write(f"{count} imported reviews would be given back whole")
        else:
            self.stdout.write(self.style.SUCCESS(f"{count} imported reviews given back whole"))
