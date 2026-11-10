"""The public notice form, for anybody, and the private page where its sender reads what came of it.

What the Digital Services Act asks of a server that hosts what others post
(art. 16): a way for anyone, with an account or not, to point at what they
believe illegal, a receipt, and the decision once it is made.
"""

from django.http import Http404
from django.shortcuts import redirect, render
from django.utils.translation import get_language
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache

from fedi.utils_remote import is_local_iri
from moviebuff.throttle import client_address, within_rolling_budget

from ..forms_reports import CATEGORY_HINTS, NoticeForm
from ..models import Notice
from ..selectors import instance_info, located
from ..services.reports import notice_file, outcome_for_the_sender

# Notices one address may send in an hour: what somebody reporting a wave of
# posts by hand sends, and short of what would bury the moderators' queue.
NOTICES_PER_HOUR = 5
# Tries at the form one address may make in an hour, refused ones included:
# each asks whether something is held here, and that is not to be asked at will.
TRIES_PER_HOUR = 30


def _where(locations: list[str]) -> tuple[str, list[str], list[str]]:
    """Return the account the addresses are about, its posts named, and what was not found."""
    account, posts, unknown = "", [], []
    for location in locations:
        found = located(location)
        if found is None:
            unknown.append(location)
            continue
        owner, note_id = found
        if account and owner != account:
            raise ValueError(location)
        account = owner
        if note_id:
            posts.append(note_id)
    return account, posts, unknown


@never_cache
def notice(request):
    form = NoticeForm(request.POST or None, initial={"locations": request.GET.get("url", "")[:500]})
    context = {"form": form, "category_hints": CATEGORY_HINTS, "info": instance_info()}
    if request.method != "POST" or not form.is_valid():
        return render(
            request, "moderation/public/notice.html", context, status=400 if form.errors else 200
        )
    if not within_rolling_budget(
        "moderation:notice-try", client_address(request), TRIES_PER_HOUR, window=3600
    ):
        form.add_error(None, _("That is a lot of tries in an hour. Try again later."))
        return render(request, "moderation/public/notice.html", context, status=429)
    if form.cleaned_data["website"]:
        # A robot: thanked like a person, kept nowhere.
        return render(request, "moderation/public/notice_sent.html", {"notice": None})
    try:
        account, posts, unknown = _where(form.cleaned_data["locations"])
    except ValueError as err:
        form.add_error(
            "locations",
            _("“%(address)s” is by another account. Send one notice per account.")
            % {"address": str(err)[:100]},
        )
        return render(request, "moderation/public/notice.html", context, status=400)
    if unknown or not account:
        form.add_error(
            "locations",
            _(
                "Nothing on this server is at “%(address)s”. Give the address of a post or an "
                "account shown here."
            )
            % {"address": (unknown or form.cleaned_data["locations"])[0][:100]},
        )
        return render(request, "moderation/public/notice.html", context, status=400)
    if not within_rolling_budget(
        "moderation:notice", client_address(request), NOTICES_PER_HOUR, window=3600
    ):
        form.add_error(None, _("That is a lot of notices in an hour. Try again later."))
        return render(request, "moderation/public/notice.html", context, status=429)
    cleaned = form.cleaned_data
    sent = notice_file(
        account=account,
        posts=posts,
        locations=cleaned["locations"],
        category=cleaned["category"],
        rules=cleaned["rules"],
        explanation=cleaned["explanation"],
        name=cleaned["name"],
        email=cleaned["email"],
        child_abuse=cleaned["child_abuse"],
        language=get_language() or "",
    )
    return redirect("about_report_status", token=sent.token)


@never_cache
def notice_status(request, token):
    """Where a notice's sender reads that it came, and what was decided."""
    sent = Notice.objects.select_related("report").filter(token=token).first() if token else None
    if sent is None:
        raise Http404
    report = sent.report
    response = render(
        request,
        "moderation/public/notice_status.html",
        {
            "notice": sent,
            "report": report,
            "outcome": "" if report.is_open else outcome_for_the_sender(report),
            "about_here": bool(report.account) and is_local_iri(report.account),
            "info": instance_info(),
        },
    )
    # The address is the key to the page: it is never handed on to another site.
    response["Referrer-Policy"] = "no-referrer"
    response["X-Robots-Tag"] = "noindex, nofollow"
    return response
