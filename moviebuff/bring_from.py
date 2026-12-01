"""One page per service a member brings their films from: linking it, and importing its history.

The halves live in :data:`connections.known_services.KNOWN` and :func:`imports.sources.sources`.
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
    """Return what ``key``'s page is drawn from, or ``None``.

    A form handed in came back refused: it is drawn in place of a blank one.
    """
    files = sources_of(key)
    service = known_services.KNOWN.get(key)
    if service is None and user.server_connections.filter(service=key).exists():
        # A kind removed from the register is still the member's to be rid of.
        service = known_services.service_named(key)
    if service is None and not files:
        return None
    live = row(user, service, **live_forms) if service is not None else None
    roads = [{"template": template} for template in (service.history_templates if service else ())]
    for source in files:
        form = UploadForm(initial={"source": source.key}, auto_id=f"id_{source.key}_%s")
        roads.append(
            {
                "template": source.road_template,
                "source": source,
                "form": form,
                **source.state(user),
            }
        )
    return {
        "key": key,
        "name": service.name if service is not None else str(files[0].label),
        "logo": logo_of(key),
        "live": live,
        "roads": roads,
        "import_job": unfinished_job(user),
        # A refused way in is drawn unfolded, or its complaint is hidden behind "Other ways".
        "refused_road": any(
            form is not None and form.errors
            for form in (live_forms.get("pull_form"), live_forms.get("pair_form"))
        ),
        # A reading under way or stopped is not hidden behind "Import again".
        "road_said": any(_reading_or_stopped(road.get("sign_in")) for road in roads),
        "last_import": latest_job_of(user, files),
        # Where the back link leads when nothing says where the member came from.
        "back_tab": "connections" if service is not None else "import",
    }


# The pages a service's page can be reached from, and led back to.
ORIGINS = ("import", "connections", "welcome", "library")
ORIGIN_KEY = "bring_from_origin"


@login_required
def bring_from(request, key):
    return render_page(request, key)


def render_page(request, key, **refused_forms):
    """Draw ``key``'s page, with any form that came back refused in place of a blank one.

    The back link is kept in the session: every button redirects here, and a redirect does not know.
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


def _reading_or_stopped(sign_in) -> bool:
    return sign_in is not None and (sign_in.started_at is not None or bool(sign_in.error))
