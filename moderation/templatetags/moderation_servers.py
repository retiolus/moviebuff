"""How a row of the servers list says its server is kept, read from the cached block lists."""

from django import template
from django.utils.html import format_html, format_html_join
from django.utils.safestring import SafeString
from django.utils.translation import gettext as _

from fedi.models import FediDomainBlock, domain_block_of, refuses_reports_from

register = template.Library()


@register.simple_tag
def server_badges(host: str) -> SafeString:
    """The badges of the block that applies to ``host``, its own or a domain's above it."""
    badges = []
    severity = domain_block_of(host)
    if severity == FediDomainBlock.Severity.SUSPEND:
        badges.append(("text-bg-danger", _("Suspended")))
    elif severity == FediDomainBlock.Severity.LIMIT:
        badges.append(("text-bg-warning", _("Limited")))
    if refuses_reports_from(host):
        badges.append(("text-bg-secondary", _("Reports refused")))
    return format_html_join(" ", '<span class="badge {}">{}</span>', badges) or format_html("")
