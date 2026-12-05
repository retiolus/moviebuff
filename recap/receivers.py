"""What the recap app hears of from accounts: a guest's history carried to an account."""

from django.contrib import messages
from django.contrib.auth.signals import user_logged_in
from django.dispatch import receiver
from django.utils.translation import gettext as _

from imports.selectors import unfinished_job
from users.models import SignUpRequest
from users.selectors_sign_ups import GUEST_SESSION_KEY, guest_of, guest_waits
from users.services import guest_joined

from .guests import take_over


@receiver(guest_joined, sender=SignUpRequest)
def carry_the_guest_over(sender, member, guest, **kwargs):
    take_over(member=member, guest=guest)


@receiver(user_logged_in)
def carry_the_guest_in(sender, request, user, **kwargs):
    """A visitor who signs in to an account they have brings the history they just imported."""
    guest = guest_of(request.session.get(GUEST_SESSION_KEY)) if request is not None else None
    # A guest a sign-up is waiting on is that account's, not the one signing in.
    if guest is None or guest_waits(guest):
        return
    if unfinished_job(user) is not None and guest.import_jobs.exists():
        messages.warning(
            request, _("Your imported history was not added: you have an import open already.")
        )
        return
    request.session.pop(GUEST_SESSION_KEY, None)
    if take_over(member=user, guest=guest):
        messages.success(request, _("Your imported history is being added to your account."))
