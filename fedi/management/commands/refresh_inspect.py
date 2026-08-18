import json

from django.core.management.base import BaseCommand, CommandError, CommandParser

from fedi.models import FediRemoteState, FediReply
from fedi.utils import normalize_ap_id


class Command(BaseCommand):
    help = "Inspect remote state for a given IRI"

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--iri", required=True, help="IRI to inspect")

    def handle(self, *args, **opts):
        iri = normalize_ap_id(opts["iri"])
        try:
            state = FediRemoteState.objects.get(ap_id=iri)
        except FediRemoteState.DoesNotExist:
            raise CommandError("IRI not found") from None

        info = {
            "ap_id": state.ap_id,
            "kind": state.kind,
            "host": state.host,
            "last_checked_at": state.last_checked_at,
            "last_success_at": state.last_success_at,
            "error_count": state.error_count,
            "next_retry_at": state.next_retry_at,
        }
        if state.kind == FediRemoteState.REPLY:
            try:
                r = FediReply.objects.get(ap_id=state.ap_id)
                info["reply"] = {
                    "deleted_at": r.deleted_at,
                    "updated_remote": r.updated_remote,
                    "edit_count": r.edit_count,
                }
            except FediReply.DoesNotExist:
                pass
        self.stdout.write(json.dumps(info, default=str))
