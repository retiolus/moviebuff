"""A member's archive of their data: asking for one, finishing it, and forgetting it.

What goes into the archive is built by :func:`moviebuff.export.write_archive`; this
holds only the life of the file and of the row that points at it.
"""

from __future__ import annotations

import logging
import os
import secrets
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone

from moviebuff.logs import log_evt

from .models import EXPORT_EVERY, EXPORT_KEPT_FOR, DataExport

logger = logging.getLogger(__name__)

# How long a file nothing points at is left alone: a build in progress, or one that has
# written its file and not yet its row, is younger than this.
ORPHAN_AFTER = timedelta(days=1)


def latest_export(user) -> DataExport | None:
    return user.data_exports.first()


def expires_at(export: DataExport) -> datetime | None:
    """When the archive stops being available, or ``None`` while it is not ready."""
    if export.ready_at is None:
        return None
    return export.ready_at + EXPORT_KEPT_FOR


def is_available(export: DataExport, *, now: datetime | None = None) -> bool:
    """Whether the member may fetch ``export`` now: ready, unexpired, and its file there."""
    now = now or timezone.now()
    path = export.path
    return (
        path is not None
        and export.failed_at is None
        and expires_at(export) is not None
        and expires_at(export) > now
        and path.is_file()
    )


def next_export_at(user, *, now: datetime | None = None) -> datetime | None:
    """When the member may ask again, or ``None`` if they may ask now.

    A build that failed does not count: it is the server's fault, not a use of the day.
    """
    now = now or timezone.now()
    recent = (
        user.data_exports.filter(failed_at__isnull=True, created_at__gt=now - EXPORT_EVERY)
        .order_by("-created_at")
        .first()
    )
    return recent.created_at + EXPORT_EVERY if recent else None


@transaction.atomic
def ask_for_export(user) -> DataExport | None:
    """Record that ``user`` asks for an archive, or return ``None`` if one was asked for today.

    The member's row is locked so that two taps on a slow phone make one archive, not two.
    The caller queues the build once the row is committed.
    """
    get_user_model().objects.select_for_update().get(pk=user.pk)
    if next_export_at(user) is not None:
        return None
    return DataExport.objects.create(user=user)


def export_dir() -> Path:
    path = Path(settings.EXPORT_DIR)
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def new_file_name(user) -> str:
    """A name only its owner is given: the token is what makes the address unguessable."""
    return f"{user.pk}-{secrets.token_urlsafe(16)}.zip"


def new_part_file() -> tuple[int, Path]:
    """Open a file to build an archive in, apart from the names a member can be given."""
    descriptor, name = tempfile.mkstemp(dir=export_dir(), suffix=".part")
    return descriptor, Path(name)


def publish(part: Path, name: str) -> int:
    """Put a finished file under its final name in one step, so a reader never sees half a zip."""
    final = export_dir() / name
    os.replace(part, final)
    return final.stat().st_size


def build_export(export: DataExport) -> bool:
    """Build the archive ``export`` stands for, tell its member, and say whether it is ready.

    A build that fails is marked and logged without the member's data: what went wrong is
    named by the kind of error and the export's number, never by its message.
    """
    # Imported here: the archive reads every app, which the users app may not at import time.
    from moviebuff.export import write_archive
    from notifications.models import Notification
    from notifications.services import tell_member

    descriptor, part = new_part_file()
    try:
        with os.fdopen(descriptor, "wb") as out:
            write_archive(export.user, out)
        name = new_file_name(export.user)
        size = publish(part, name)
    except Exception as err:  # a worker's border: whatever broke, the member is told it failed
        part.unlink(missing_ok=True)
        fail(export)
        logger.error("Data export %s failed (%s)", export.pk, type(err).__name__)
        return False
    if not finish(export, name=name, size=size):
        # The account left while the archive was being built.
        (export_dir() / name).unlink(missing_ok=True)
        return False
    tell_member(
        export.user,
        kind=Notification.EXPORT,
        key=f"export:{export.pk}",
        url=reverse("data_export"),
    )
    log_evt("data_export.ready", export=export.pk)
    return True


def finish(export: DataExport, *, name: str, size: int) -> bool:
    """Mark ``export`` ready. Returns ``False`` when its row is gone, the account having left."""
    return bool(
        DataExport.objects.filter(pk=export.pk, ready_at__isnull=True).update(
            file_name=name, size=size, ready_at=timezone.now()
        )
    )


def fail(export: DataExport) -> None:
    DataExport.objects.filter(pk=export.pk, ready_at__isnull=True).update(failed_at=timezone.now())


def drop_old_exports(*, now: datetime | None = None) -> int:
    """Delete the archives past their days, the rows whose file is gone, and stray files.

    Returns how many rows went. A file goes with its row (``users.models.remove_the_archive``).
    """
    now = now or timezone.now()
    cutoff = now - EXPORT_KEPT_FOR
    expired = DataExport.objects.filter(
        Q(ready_at__lt=cutoff) | Q(ready_at__isnull=True, created_at__lt=cutoff)
    )
    gone = 0
    for export in expired:
        export.delete()
        gone += 1
    for export in DataExport.objects.filter(ready_at__isnull=False):
        path = export.path
        if path is None or not path.is_file():
            export.delete()
            gone += 1
    _forget_stray_files(now)
    if gone:
        log_evt("data_export.forgotten", count=gone)
    return gone


def _forget_stray_files(now: datetime) -> None:
    """Delete what a crashed build left: files in the directory no row names."""
    directory = Path(settings.EXPORT_DIR)
    if not directory.is_dir():
        return
    known = set(DataExport.objects.exclude(file_name="").values_list("file_name", flat=True))
    cutoff = (now - ORPHAN_AFTER).timestamp()
    for entry in directory.iterdir():
        if entry.name in known or not entry.is_file():
            continue
        try:
            if entry.stat().st_mtime < cutoff:
                entry.unlink()
        except OSError as err:
            log_evt("data_export.stray_kept", level="WARNING", error=type(err).__name__)
