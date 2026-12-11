"""Look up again the doubtful rows of the Letterboxd imports waiting for review."""

from django.core.management.base import BaseCommand

from imports.models import ImportJob
from imports.services import rescan_doubtful
from imports.tasks import queue_scan


class Command(BaseCommand):
    help = "Send the doubtful rows of Letterboxd imports waiting for review back to the lookup"

    def handle(self, *args, **opts):
        jobs = ImportJob.objects.filter(
            source="letterboxd", state=ImportJob.REVIEW, unreviewed=False
        ).order_by("pk")
        rows = imports = 0
        for job in jobs:
            count = rescan_doubtful(job)
            if count and queue_scan(job):
                rows += count
                imports += 1
        self.stdout.write(
            self.style.SUCCESS(f"{rows} doubtful rows of {imports} imports sent back to the lookup")
        )
