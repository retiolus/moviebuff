"""The pages anybody reads about this server: who runs it, its rules, its terms, its policies."""

from django.contrib.auth import get_user_model
from django.http import Http404
from django.shortcuts import redirect, render
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from ..selectors import (
    CLOSED_COOKIE,
    CLOSED_COOKIE_AGE,
    CLOSED_COOKIE_SALT,
    active_rules,
    closed_in_cookie,
    instance_info,
    running_announcements,
)
from ..selectors_servers import moderated_servers
from ..services.instance import announcement_dismiss


def about(request):
    info = instance_info()
    contact = None
    if info.contact_username:
        contact = (
            get_user_model()
            .objects.filter(username__iexact=info.contact_username, is_active=True)
            .first()
        )
    return render(
        request,
        "moderation/public/about.html",
        {
            "info": info,
            "rules": active_rules(),
            "contact": contact,
            "announcements": running_announcements(),
            "moderated": list(moderated_servers()),
        },
    )


def terms(request):
    return render(request, "moderation/public/terms.html", {"info": instance_info()})


def privacy(request):
    return render(request, "moderation/public/privacy.html", {"info": instance_info()})


def legal(request):
    return render(request, "moderation/public/legal.html", {"info": instance_info()})


@require_POST
def announcement_dismiss_view(request, announcement_id):
    """Close a running announcement for this reader: on their account, or in a signed cookie.

    Only a running one: closing anything else would remember an id for nothing.
    """
    running = {a.pk for a in running_announcements()}
    if announcement_id not in running:
        raise Http404
    closed = (closed_in_cookie(request) & running) | {announcement_id}
    if request.user.is_authenticated:
        announcement_dismiss(user=request.user, announcement_ids=closed)
    target = request.POST.get("next") or "/"
    if not url_has_allowed_host_and_scheme(
        target, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        target = "/"
    if request.headers.get("HX-Request") == "true":
        response = render(request, "moderation/components/announcement_closed.html")
    else:
        response = redirect(target)
    if request.user.is_authenticated:
        response.delete_cookie(CLOSED_COOKIE)
    else:
        response.set_signed_cookie(
            CLOSED_COOKIE,
            ",".join(str(pk) for pk in sorted(closed)),
            salt=CLOSED_COOKIE_SALT,
            max_age=CLOSED_COOKIE_AGE,
            secure=request.is_secure(),
            httponly=True,
            samesite="Lax",
        )
    return response
