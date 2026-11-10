"""What ends on its own: the year an account's origin is kept."""

from __future__ import annotations

from datetime import datetime

from django.utils import timezone

from moviebuff.logs import log_evt

from .models import ORIGIN_KEPT_FOR, AccountOrigin


def drop_old_origins(*, now: datetime | None = None) -> int:
    """Delete the account origins kept past their year. Returns how many."""
    now = now or timezone.now()
    gone, _ = AccountOrigin.objects.filter(created_at__lt=now - ORIGIN_KEPT_FOR).delete()
    if gone:
        log_evt("account_origin.forgotten", count=gone)
    return gone
