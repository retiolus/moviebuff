"""A visitor's recap before signing up (:mod:`users.guests`), and what a sign-up does with it."""

from __future__ import annotations

from django.db import transaction

from imports import services as imports
from imports import tasks as import_tasks
from moviebuff.logs import log_evt
from moviebuff.year_review import recap_year
from users.selectors_sign_ups import GUEST_SESSION_KEY
from users.services import erase_account


def offered_year(today) -> int:
    """The year a visitor is offered the recap of: the one being made, else this one."""
    return recap_year(today) or today.year


def erase(request, guest) -> None:
    """Erase a guest account at its visitor's word, and forget it in this browser."""
    erase_account(guest)
    request.session.pop(GUEST_SESSION_KEY, None)
    log_evt("guest.erased_by_visitor")


@transaction.atomic
def take_over(*, member, guest) -> bool:
    """Give a member the imports of a guest account, then erase it; ``False`` if it held none.

    A reading still on its way off the visitor's server ends with the guest.
    """
    had = guest.import_jobs.exists()
    writing = imports.hand_over(guest, member)
    erase_account(guest)
    for job in writing:
        transaction.on_commit(lambda job=job: import_tasks.queue_apply(job))
    log_evt("guest.joined", imports=len(writing))
    return had
