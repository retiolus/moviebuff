from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError

from moderation.services.accounts import two_factor_off


class Command(BaseCommand):
    help = (
        "Turn off two-step sign-in for a member who lost their phone and their backup "
        "codes. Be sure who is asking first: their address was never verified."
    )

    def add_arguments(self, parser):
        parser.add_argument("username")

    def handle(self, *args, username, **options):
        user = get_user_model().objects.filter(username__iexact=username.lstrip("@")).first()
        if user is None:
            raise CommandError(f"Nobody here is called {username}.")
        if two_factor_off(by=None, user=user, via="command line"):
            self.stdout.write(f"Two-step sign-in is off for @{user.get_username()}.")
        else:
            self.stdout.write(f"@{user.get_username()} had not turned two-step sign-in on.")
