"""The health tab: whether this server's machinery is running, read from where it can be."""

from django.shortcuts import render

from ..access import staff_required
from ..models import Capability
from ..sections import sections_for
from ..selectors_health import health_report
from ..selectors_releases import release_standing


@staff_required(Capability.VIEW_DEVOPS)
def moderation_health(request):
    return render(
        request,
        "moderation/health.html",
        {
            "sections": sections_for(request.user, "health"),
            "report": health_report(),
            "release": release_standing(),
        },
    )
