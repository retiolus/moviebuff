"""One page per service a member brings their films from: linking it, and its history.

A member thinks of Jellyfin as one thing, not as an import on one tab and a
connection on another, so this page draws both halves of a service in one place:
how to link it so that what they watch arrives on its own, and how to bring
across what they watched before. A service with only a file to offer is the same
page with only the second half.

The halves are owned by their apps and described in their registers —
:data:`connections.known_services.KNOWN` and :func:`imports.sources.sources` — so
a service added to either is drawn here without this module learning its name.
The page also stands on its own outside Settings, which is what lets a new
member be sent to it straight after signing up.
"""

from __future__ import annotations

from django.contrib.auth.decorators import login_required
from django.http import Http404
from django.shortcuts import render

from connections import known_services
from connections.rows import row
from imports.forms import UploadForm
from imports.selectors import latest_job_of, unfinished_job
from imports.sources import sources_of
from moviebuff.service_tiles import logo_of

TEMPLATE = "moviebuff/bring_from.html"


def page(user, key, **live_forms) -> dict | None:
    """Return what ``key``'s page is drawn from, or ``None`` if nothing answers to it.

    A form handed in is one that came back refused, drawn in place of a blank one
    so that its complaint and what was typed stay where the member typed them.
    """
    files = sources_of(key)
    service = known_services.KNOWN.get(key)
    if service is None and user.server_connections.filter(service=key).exists():
        # A kind taken out of the register since: still the member's to be rid of.
        service = known_services.service_named(key)
    if service is None and not files:
        return None
    live = row(user, service, **live_forms) if service is not None else None
    roads = [{"template": template} for template in (service.history_templates if service else ())]
    for source in files:
        form = UploadForm(initial={"source": source.key}, auto_id=f"id_{source.key}_%s")
        roads.append({"template": source.road_template, "source": source, "form": form})
    return {
        "key": key,
        "name": service.name if service is not None else str(files[0].label),
        "logo": logo_of(key),
        "live": live,
        "roads": roads,
        "import_job": unfinished_job(user),
        # A way in that came back refused is drawn unfolded, or its complaint
        # would be hidden behind "Other ways".
        "refused_road": any(
            form is not None and form.errors
            for form in (live_forms.get("pull_form"), live_forms.get("pair_form"))
        ),
        "last_import": latest_job_of(user, files),
        # Where the back link leads when nothing says where the member came from.
        "back_tab": "connections" if service is not None else "import",
    }


# The tabs a service's page can be reached from, and so led back to.
ORIGINS = ("import", "connections")
ORIGIN_KEY = "bring_from_origin"


@login_required
def bring_from(request, key):
    """Draw one service's page."""
    return render_page(request, key)


def render_page(request, key, **refused_forms):
    """Draw ``key``'s page, with any form that came back refused in place of a blank one.

    The back link leads to the tab the member came from. It is said once, by the
    tile they pressed, and kept for the service in their session: every button
    on the page comes back here by redirect, and the redirect does not know.
    """
    context = page(request.user, key, **refused_forms)
    if context is None:
        raise Http404
    origins = request.session.get(ORIGIN_KEY) or {}
    said = request.GET.get("from")
    if said in ORIGINS and origins.get(key) != said:
        request.session[ORIGIN_KEY] = {**origins, key: said}
        origins = request.session[ORIGIN_KEY]
    if origins.get(key) in ORIGINS:
        context["back_tab"] = origins[key]
    return render(request, TEMPLATE, context)
