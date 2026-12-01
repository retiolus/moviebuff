"""A member's recap of a year: made and taken back by them, read by whoever has its key."""

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import get_language
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from fedi.audience import Visibility
from fedi.utils import absolute_url
from moviebuff.time_zones import counting_days_for
from moviebuff.visibility import default_for
from moviebuff.year_facts import revive
from moviebuff.year_page import draw
from users.models import HIDDEN_RESTRICTIONS, get_or_create_profile

from .forms import PublishForm, RecapForm
from .models import Recap
from .services import (
    can_make,
    can_remake,
    closes_on,
    dismiss_banner,
    known_year,
    make_recap,
    opens_on,
    publish_recap,
    revoke_recap,
)


def shareable(visibility: str) -> str:
    """The member's usual visibility, unless it is one nobody else reads."""
    return Visibility.PUBLIC if visibility == Visibility.DIRECT else visibility


def _known(year: int) -> None:
    if not known_year(year, timezone.localdate()):
        raise Http404


@login_required
def manage(request, year):
    """Where a member makes their recap of ``year``, finds its link, or takes it back."""
    _known(year)
    today = timezone.localdate()
    recap = Recap.objects.filter(user=request.user, year=year).defer("card").first()
    return render(
        request,
        "recap/manage.html",
        {
            "year": year,
            "recap": recap,
            "form": RecapForm(instance=recap),
            "can_make": can_make(year, today),
            "can_remake": can_remake(year, today),
            "opens_on": opens_on(year),
            "closes_on": closes_on(year),
            "link": absolute_url(recap.get_absolute_url()) if recap else "",
            "publish": _publish_form(request.user, recap),
        },
    )


def _publish_form(user, recap) -> PublishForm | None:
    """The form posting the recap's link, or ``None`` when no post may carry it."""
    offered = recap.post_visibilities if recap else []
    if not offered:
        return None
    usual = shareable(default_for(user))
    return PublishForm(
        initial={
            "text": _("My %(year)s in movies and series 🎬") % {"year": recap.year},
            "visibility": usual if usual in offered else offered[0],
        },
        visibilities=offered,
    )


@login_required
@require_POST
def make(request, year):
    _known(year)
    form = RecapForm(request.POST)
    if form.is_valid():
        key = Recap.objects.filter(user=request.user, year=year).values_list("key", flat=True)
        before = key.first()
        try:
            recap = make_recap(
                user=request.user,
                year=year,
                audience=form.cleaned_data["audience"],
                language=get_language(),
            )
        except ValidationError as error:
            messages.error(request, " ".join(error.messages))
        else:
            if before and recap.key != before:
                messages.success(request, _("Your recap is ready, at a new link."))
            else:
                messages.success(request, _("Your recap is ready."))
    return redirect("recap_manage", year=year)


@login_required
@require_POST
def publish(request, year):
    _known(year)
    recap = get_object_or_404(Recap.objects.defer("card"), user=request.user, year=year)
    form = PublishForm(request.POST, visibilities=recap.post_visibilities)
    if not form.is_valid():
        if "visibility" in form.errors:
            messages.error(request, _("Choose who sees the post again."))
        else:
            messages.error(request, _("The post could not be written: check its words."))
        return redirect("recap_manage", year=year)
    try:
        publish_recap(
            user=request.user,
            year=year,
            text=form.cleaned_data["text"],
            visibility=form.cleaned_data["visibility"],
            link=absolute_url(recap.get_absolute_url()),
        )
    except ValidationError as error:
        messages.error(request, " ".join(error.messages))
    else:
        messages.success(request, _("Posted on your profile."))
    return redirect("recap_manage", year=year)


@login_required
@require_POST
def dismiss(request, year):
    """Close the banner announcing the recap of ``year``, for good."""
    _known(year)
    dismiss_banner(user=request.user, year=year)
    if request.headers.get("HX-Request") == "true":
        return HttpResponse("")
    target = request.POST.get("next") or "/"
    if not url_has_allowed_host_and_scheme(
        target, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        target = "/"
    return redirect(target)


@login_required
@require_POST
def revoke(request, year):
    _known(year)
    if revoke_recap(user=request.user, year=year):
        messages.success(request, _("The link no longer works."))
    return redirect("recap_manage", year=year)


def card(request, key):
    """The recap's picture, for link previews and to download."""
    recap = get_object_or_404(Recap.objects.select_related("user"), key=key, card__isnull=False)
    if get_or_create_profile(recap.user).restriction in HIDDEN_RESTRICTIONS:
        raise Http404
    response = HttpResponse(bytes(recap.card), content_type="image/png")
    response["X-Robots-Tag"] = "noindex, noarchive"
    return response


def shared(request, key):
    """A recap read by whoever was given its link, signed in or not; kept out of search engines."""
    recap = get_object_or_404(Recap.objects.select_related("user").defer("card"), key=key)
    if get_or_create_profile(recap.user).restriction in HIDDEN_RESTRICTIONS:
        raise Http404
    card_url = absolute_url(recap.get_card_url()) if recap.card_drawn_at else ""
    # Its days are its owner's, whoever reads it.
    with counting_days_for(recap.user):
        year = draw(revive(recap.facts))
    # A recap of public entries leads to the member's shelves, which show a visitor the same titles.
    if recap.audience == Recap.Audience.PUBLIC:
        year["shelf"] = reverse("actor", args=[recap.user.username]) + "?tab=watched"
    response = render(
        request,
        "recap/shared.html",
        {"recap": recap, "owner": recap.user, "year": year, "card_url": card_url},
    )
    response["X-Robots-Tag"] = "noindex, noarchive"
    return response
