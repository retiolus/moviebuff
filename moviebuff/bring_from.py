"""One page per service a member brings their films from: linking it, and importing its history.

The halves live in :data:`connections.known_services.KNOWN` and :func:`imports.sources.sources`.
"""

from __future__ import annotations

from django.contrib.auth.decorators import login_required
from django.http import Http404
from django.shortcuts import render
from django.urls import reverse
from django.utils.http import urlencode

from connections import known_services
from connections.forms import pair_form_for, pull_form_for
from connections.rows import form_ids, row
from imports.forms import UploadForm
from imports.plex import client_id_named
from imports.selectors import latest_job_of, unfinished_job
from imports.sources import sources_of
from moviebuff.service_tiles import logo_of
from users.guests import acting, guest_name, is_guest, keep_label

TEMPLATE = "moviebuff/bring_from.html"


def page(user, key, *, upload_form=None, **live_forms) -> dict | None:
    """Return what ``key``'s page is drawn from, or ``None``; ``user`` is ``None`` for a visitor.

    A form handed in came back refused: it is drawn in place of a blank one.
    """
    files = sources_of(key)
    service = known_services.KNOWN.get(key)
    if (
        service is None
        and user is not None
        and user.server_connections.filter(service=key).exists()
    ):
        # A kind removed from the register is still the member's to be rid of.
        service = known_services.service_named(key)
    if service is None and not files:
        return None
    live = row(user, service, **live_forms) if service is not None else None
    roads = [{"template": template} for template in (service.history_templates if service else ())]
    for source in files:
        form = UploadForm(initial={"source": source.key}, auto_id=f"id_{source.key}_%s")
        if upload_form is not None and upload_form["source"].value() == source.key:
            form = upload_form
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
        "import_job": unfinished_job(user) if user is not None else None,
        # A refused way in is drawn unfolded, or its complaint is hidden behind "Other ways".
        "refused_road": any(
            form is not None and form.errors
            for form in (live_forms.get("pull_form"), live_forms.get("pair_form"), upload_form)
        ),
        # A reading under way or stopped is not hidden behind "Import again".
        "road_said": any(_reading_or_stopped(road.get("sign_in")) for road in roads),
        "last_import": latest_job_of(user, files) if user is not None else None,
        # Where the back link leads when nothing says where the member came from.
        "back_tab": "connections" if service is not None else "import",
    }


def visitor_page_url(key) -> str:
    """Where ``key``'s page is for a visitor, signed in or not, beside their recap."""
    return f"{reverse('guest_recap')}?{urlencode({'service': key})}"


def page_url(user, key) -> str:
    """Where ``key``'s page is for ``user``."""
    return visitor_page_url(key) if is_guest(user) else reverse("bring_from", args=[key])


def sent_forms(key, data) -> dict:
    """The form ``data`` was sent from on ``key``'s page, filled again but not judged.

    Judged, a Jellyfin address is looked up: not for a request that kept nothing.
    """
    service = known_services.KNOWN.get(key)
    gesture = data.get("then")
    if service is not None and gesture in ("pair", "pull"):
        build, name, road = (
            (pair_form_for, "pair_form", "pair_")
            if gesture == "pair"
            else (pull_form_for, "pull_form", "")
        )
        form = build(service, auto_id=form_ids(key, road))
        form.initial = {field: data.get(field, "") for field in form.fields if field != "token"}
        return {name: form}
    if source_key := data.get("source"):
        form = UploadForm(initial={"source": source_key}, auto_id=f"id_{source_key}_%s")
        return {"upload_form": form}
    return {}


def _road_sent(data) -> str:
    """Which way in ``data`` came from, as the boxes on the page name theirs."""
    return data.get("then") or data.get("source") or "plex"


def _for_visitors(request, context, keep_error="") -> dict:
    """What a visitor's page adds: only ways in that read a history once, and their word first."""
    guest = getattr(request, "guest", None)
    for road in context["roads"]:
        if guest is None and road.get("source") and road["source"].key == "plex":
            # Opened from the browser, as for a member, or Plex warns of another device.
            road["client"] = client_id_named(guest_name(request))
    reading = (context["live"] or {}).get("connection")
    return {
        **context,
        "visitor": True,
        # The guest account counts the visitor's days in their zone, which only the browser knows.
        "keeps_time_zone": True,
        "keep": "users/components/guest_keep.html",
        "keep_ticked": guest is not None,
        "keep_label": keep_label(),
        "keep_error": keep_error,
        "keep_road": _road_sent(request.POST) if keep_error else "",
        "refused_road": context["refused_road"] or bool(keep_error),
        "import_job": None,
        "last_import": None,
        # Read off the visitor's server by a worker: the page looks again until it is there.
        "refresh": bool(reading and reading.is_pulling)
        or any(_reading(road.get("sign_in")) for road in context["roads"]),
    }


# The pages a service's page can be reached from, and led back to.
ORIGINS = ("import", "connections", "welcome", "library")
ORIGIN_KEY = "bring_from_origin"


@login_required
def bring_from(request, key):
    return render_page(request, key)


def render_page(request, key, *, status=200, keep_error="", **refused_forms):
    """Draw ``key``'s page, with any form that came back refused in place of a blank one.

    The back link is kept in the session: every button redirects here, and a redirect does not know.
    ``keep_error`` says why a visitor's history was not kept.
    """
    user = acting(request)
    context = page(user if user.is_authenticated else None, key, **refused_forms)
    if context is None:
        raise Http404
    if not request.user.is_authenticated:
        return render(request, TEMPLATE, _for_visitors(request, context, keep_error), status=status)
    origins = request.session.get(ORIGIN_KEY) or {}
    said = request.GET.get("from")
    if said in ORIGINS and origins.get(key) != said:
        request.session[ORIGIN_KEY] = {**origins, key: said}
        origins = request.session[ORIGIN_KEY]
    if origins.get(key) in ORIGINS:
        context["back_tab"] = origins[key]
    return render(request, TEMPLATE, context, status=status)


def _reading(sign_in) -> bool:
    return sign_in is not None and sign_in.is_reading


def _reading_or_stopped(sign_in) -> bool:
    return sign_in is not None and (sign_in.started_at is not None or bool(sign_in.error))
