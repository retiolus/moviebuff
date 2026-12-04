"""What the recap app hears of from accounts: a guest's sign-up going through."""

from django.dispatch import receiver

from users.models import SignUpRequest
from users.services import guest_joined

from .guests import take_over


@receiver(guest_joined, sender=SignUpRequest)
def carry_the_guest_over(sender, member, guest, **kwargs):
    take_over(member=member, guest=guest)
