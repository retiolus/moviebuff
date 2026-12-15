"""A member's recap of a year: made and taken back by them, read by whoever has its key."""

import datetime
import io
import zipfile

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import get_language, ngettext
from django.utils.translation import gettext as _
from django.views.decorators.http import condition, require_POST

from fedi.audience import Visibility
from fedi.services.recap_notes import UPDATE, standing_posts
from fedi.services.recap_pieces import PICTURES_MOST
from fedi.utils import absolute_url
from moviebuff.landing import services
from moviebuff.time_zones import counting_days_for
from moviebuff.visibility import default_for
from moviebuff.year_facts import revive
from moviebuff.year_page import draw
from moviebuff.year_review import recap_closes_on, recap_opens_on
from users.models import HIDDEN_RESTRICTIONS, get_or_create_profile

from .descriptions import card_words
from .forms import PicturesForm, PublishForm, RecapForm
from .models import POST, POST_VISIBILITIES, Moment, Recap, RecapPicture
from .selectors import not_public, picture_bytes, picture_files
from .services import (
    can_make,
    can_remake,
    dismiss_banner,
    known_year,
    make_recap,
    publish_recap,
    revoke_recap,
)

# Pictures not drawn by then are not coming: the page stops asking for them.
DRAWN_WITHIN = datetime.timedelta(minutes=5)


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
    files = picture_files(recap) if recap and recap.card_drawn_at else []
    stories = [_story(recap, moment, name) for moment, name in files if moment != POST]
    posted = standing_posts(request.user, year).only("visibility").first() if recap else None
    return render(
        request,
        "recap/manage.html",
        {
            "year": year,
            "recap": recap,
            "drawing": recap is not None
            and recap.card_drawn_at is None
            and timezone.now() - recap.made_at < DRAWN_WITHIN,
            "form": RecapForm(instance=recap),
            "can_make": can_make(year, today),
            "can_remake": can_remake(year, today),
            "opens_on": recap_opens_on(year),
            "closes_on": recap_closes_on(year),
            "link": absolute_url(recap.get_absolute_url()) if recap else "",
            "publish": _publish_form(request.user, recap, posted),
            "posted": posted is not None,
            "not_public": not_public(recap) if recap else 0,
            "picks": _picks(recap, stories),
            "most": PICTURES_MOST,
            "stories": stories,
            "post_name": files[-1][1] if files else "",
            "share_labels": {
                n: ngettext("Share %(counter)s picture…", "Share %(counter)s pictures…", n)
                % {"counter": n}
                for n in range(1, len(Moment) + 1)
            },
        },
    )


def _story(recap, moment: str, name: str) -> dict:
    """A story as its owner's page offers it, at an address that changes with each drawing."""
    drawn = int(recap.card_drawn_at.timestamp())
    return {
        "moment": moment,
        "label": Moment(moment).label,
        "url": reverse("recap_picture", args=[recap.year, moment]) + f"?v={drawn}",
        "name": name,
    }


def _picks(recap, stories: list[dict]) -> list[dict]:
    """The pictures the post form offers to tick, the stories but the wall ticked at first."""
    if recap is None or not recap.card_drawn_at:
        return []
    ticked = [each["moment"] for each in stories if each["moment"] != Moment.MOVIES]
    shown = [*stories, {"moment": POST, "label": _("Link picture"), "url": recap.get_card_url()}]
    return [{**each, "ticked": each["moment"] in ticked[:PICTURES_MOST]} for each in shown]


def _publish_form(user, recap, posted) -> PublishForm | None:
    """The form posting the recap's link, or ``None`` before it is made."""
    if recap is None:
        return None
    usual = posted.visibility if posted else shareable(default_for(user))
    stops_on = recap.stops_on()
    text = (
        _("My %(year)s in movies and series, as of %(day)s 🎬")
        % {"year": recap.year, "day": date_format(stops_on, "j F")}
        if stops_on
        else _("My %(year)s in movies and series 🎬") % {"year": recap.year}
    )
    return PublishForm(
        initial={
            "text": text,
            "visibility": usual
            if usual in recap.discreet_visibilities or posted
            else Visibility.FOLLOWERS,
        },
        visibilities=POST_VISIBILITIES,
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
    form = PublishForm(request.POST, visibilities=POST_VISIBILITIES)
    if not form.is_valid():
        if "visibility" in form.errors:
            messages.error(request, _("Choose who sees the post again."))
        elif "pictures" in form.errors:
            messages.error(request, " ".join(form.errors["pictures"]))
        else:
            messages.error(request, _("The post could not be written: check its words."))
        return redirect("recap_manage", year=year)
    try:
        act = publish_recap(
            user=request.user,
            year=year,
            text=form.cleaned_data["text"],
            visibility=form.cleaned_data["visibility"],
            link=absolute_url(recap.get_absolute_url()),
            pictures=form.cleaned_data["pictures"],
            language=get_language(),
        )
    except ValidationError as error:
        messages.error(request, " ".join(error.messages))
    else:
        if act.type == UPDATE:
            messages.success(request, _("Your post was updated."))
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


@login_required
def picture(request, year, moment):
    """One of the member's stories of ``year``; its address changes when it is drawn again."""
    _known(year)
    found = get_object_or_404(
        RecapPicture, recap__user=request.user, recap__year=year, moment=moment
    )
    response = HttpResponse(bytes(found.png), content_type="image/png")
    response["X-Robots-Tag"] = "noindex, noarchive"
    response["Cache-Control"] = "private, max-age=31536000, immutable"
    return response


@login_required
def pictures(request, year):
    """The ticked pictures of ``year`` to keep: one as it is, several in a zip."""
    _known(year)
    recap = get_object_or_404(
        Recap.objects.defer("card"), user=request.user, year=year, card__isnull=False
    )
    form = PicturesForm(request.GET)
    if not form.is_valid():
        messages.error(request, " ".join(form.errors["moment"]))
        return redirect("recap_manage", year=year)
    asked = form.cleaned_data["moment"]
    found = picture_bytes(recap, asked)
    files = [(name, found[moment]) for moment, name in picture_files(recap) if moment in found]
    if not files:
        raise Http404
    name, body, kind = *files[0], "image/png"
    if len(files) > 1:
        buffer = io.BytesIO()
        # PNGs are compressed already.
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_STORED) as archive:
            for each, png in files:
                archive.writestr(each, png)
        name, body, kind = f"moviebuff-{year}.zip", buffer.getvalue(), "application/zip"
    response = HttpResponse(body, content_type=kind)
    response["Content-Disposition"] = f'attachment; filename="{name}"'
    return response


def _drawn_at(request, key, moment=None):
    return Recap.objects.filter(key=key).values_list("card_drawn_at", flat=True).first()


def _served(png: bytes) -> HttpResponse:
    """A recap's picture as others read it: out of search engines, asked again before each use."""
    response = HttpResponse(png, content_type="image/png")
    response["X-Robots-Tag"] = "noindex, noarchive"
    # Same address once drawn again or taken back: a copy is kept, never used unchecked.
    response["Cache-Control"] = "public, no-cache"
    return response


@condition(last_modified_func=_drawn_at)
def card(request, key):
    """The recap's picture, for link previews and to download."""
    recap = get_object_or_404(
        Recap.objects.select_related("user").defer("facts"), key=key, card__isnull=False
    )
    if get_or_create_profile(recap.user).restriction in HIDDEN_RESTRICTIONS:
        raise Http404
    return _served(bytes(recap.card))


@condition(last_modified_func=_drawn_at)
def story(request, key, moment):
    """One of the recap's stories, for the posts that carry it."""
    found = get_object_or_404(
        RecapPicture.objects.select_related("recap__user").defer("recap__card", "recap__facts"),
        recap__key=key,
        moment=moment,
    )
    if get_or_create_profile(found.recap.user).restriction in HIDDEN_RESTRICTIONS:
        raise Http404
    return _served(bytes(found.png))


def shared(request, key):
    """A recap read by whoever was given its link, signed in or not; kept out of search engines."""
    recap = get_object_or_404(Recap.objects.select_related("user").defer("card"), key=key)
    if get_or_create_profile(recap.user).restriction in HIDDEN_RESTRICTIONS:
        raise Http404
    card_url = absolute_url(recap.get_card_url()) if recap.card_drawn_at else ""
    # Its days are its owner's, whoever reads it.
    with counting_days_for(recap.user):
        year = draw(revive(recap.facts), recap.stops_on())
    # A recap of public entries leads to the member's shelves, which show a visitor the same titles.
    if recap.audience == Recap.Audience.PUBLIC:
        year["shelf"] = reverse("actor", args=[recap.user.username]) + "?tab=watched"
    response = render(
        request,
        "recap/shared.html",
        {
            "recap": recap,
            "owner": recap.user,
            "year": year,
            "card_url": card_url,
            "card_alt": card_words(recap.user.username, year),
            "services": services(),
        },
    )
    response["X-Robots-Tag"] = "noindex, noarchive"
    return response
