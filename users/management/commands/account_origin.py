from django.core.management.base import BaseCommand, CommandError

from users.models import AccountOrigin


class Command(BaseCommand):
    help = (
        "Print the origin kept for an account (the address it was made from and when): "
        "for a judge's requisition only. Name the account by its username or its id."
    )

    def add_arguments(self, parser):
        parser.add_argument("account", help="A username, or the numeric id of the account.")

    def handle(self, *args, account, **options):
        account = account.lstrip("@")
        rows = AccountOrigin.objects.filter(username__iexact=account)
        if account.isdigit():
            rows = AccountOrigin.objects.filter(user_id=int(account)) | rows
        rows = list(rows.distinct())
        if not rows:
            raise CommandError(
                f"No origin is kept for {account}: the account was not made by a sign-up, "
                "or its year is over."
            )
        for row in rows:
            self.stdout.write(
                f"{row.username} (id {row.user_id})\t{row.created_at.isoformat()}\t{row.ip or '-'}"
            )
