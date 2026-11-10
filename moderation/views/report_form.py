"""A member reporting an account, or one of its posts, to this server's moderators.

What is wrong with it, which of its recent posts show it, and whether the
report goes on to the account's own server too, sent by this server so that
the member is never named there.
"""

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404
from django.shortcuts import redirect, render
from django.utils.translation import gettext as _

from fedi.forms import AccountForm
from fedi.models import NOTE_ID_MAX
from fedi.selectors import described_account
from fedi.services.reactions import author_of, known_post
from fedi.services.reports import (
    described_post,
    file_report,
    reportable_post,
    reportable_posts,
)
from fedi.utils import same_actor
from fedi.utils_actor import actor_of
from fedi.views import safe_next
from fedi.views_blocks import page_of
from moviebuff.throttle import within_rolling_budget

from ..forms_reports import CATEGORY_HINTS, MemberReportForm
from ..services.reports import cited

# Reports a member may file in an hour. Far past what anyone reporting in good
# faith files, and short of what would bury the moderators' queue.
REPORTS_PER_HOUR = 20


class _Named(forms.Form):
    """What the address names, refused before any lookup when it could name nothing."""

    post = forms.CharField(max_length=NOTE_ID_MAX, required=False)
    account = forms.CharField(max_length=NOTE_ID_MAX, required=False)


def _named(actor, data) -> tuple[str, dict | None]:
    """Return the account reported and the post the member came from, or raise ``Http404``.

    A post names its author, so a report of one never takes the account from
    the form: a hidden field cannot be edited into a report of somebody else.
    """
    asked = _Named(data)
    if not asked.is_valid():
        raise Http404
    note_id = asked.cleaned_data["post"]
    if note_id:
        post = reportable_post(note_id, reader=actor)
        account = author_of(post) if post is not None else ""
        came_from = _described(actor, post, note_id) if post is not None else None
    else:
        named = AccountForm({"account": asked.cleaned_data["account"]})
        account = named.cleaned_data["account"] if named.is_valid() else ""
        came_from = None
    if not account or same_actor(account, actor.actor_id):
        raise Http404
    return account, came_from


def _described(actor, post: dict, note_id: str) -> dict:
    """The post a member came from, shown only as far as they may read it.

    A post by an account kept from them may be reported but is read only if
    anybody may read it: a block or a mute is no way into what its author kept
    to their followers.
    """
    shown = described_post(post, note_id)
    if known_post(note_id, reader=actor) is None and known_post(note_id, reader=None) is None:
        shown.update(published=None, summary="", excerpt="")
    return shown


def _offered(actor, account, came_from) -> list[dict]:
    """The posts the form offers to tick: the one the member came from first, then the latest."""
    latest = reportable_posts(account, reader=actor)
    if came_from is None:
        return latest
    first = next((post for post in latest if post["note_id"] == came_from["note_id"]), came_from)
    return [first, *(post for post in latest if post["note_id"] != came_from["note_id"])]


@login_required
def report(request):
    """Ask what is wrong, then put the account before the moderators."""
    actor = actor_of(request.user)
    if actor is None:
        raise Http404
    data = request.POST if request.method == "POST" else request.GET
    account, came_from = _named(actor, data)
    offered = _offered(actor, account, came_from)
    who = described_account(account)
    back = safe_next(request) or page_of(who)
    initial = {"account": data.get("account", ""), "post": data.get("post", "")}
    if came_from is not None:
        initial["posts"] = [came_from["note_id"]]
    form = MemberReportForm(
        request.POST if request.method == "POST" else None, initial=initial, offered=offered
    )
    context = {
        "form": form,
        "who": who,
        "offered": offered,
        "next": back,
        "category_hints": CATEGORY_HINTS,
    }
    if request.method != "POST" or not form.is_valid():
        return render(
            request, "moderation/report_form.html", context, status=400 if form.errors else 200
        )
    if not within_rolling_budget("fedi:report", request.user.pk, REPORTS_PER_HOUR, window=3600):
        messages.error(request, _("That is a lot of reports in an hour. Try again later."))
        return render(request, "moderation/report_form.html", context, status=429)
    cleaned = form.cleaned_data
    file_report(
        reporter=request.user,
        account=account,
        posts=cleaned["posts"],
        comment=cleaned["comment"],
        forward=cleaned["forward"],
        category=cleaned["category"],
        rules=cited(cleaned["rules"]),
    )
    messages.success(
        request,
        _("Thank you. The moderators of %(server)s will look at it.")
        % {"server": settings.ACTIVITYPUB_DOMAIN.removeprefix("https://")},
    )
    return redirect(back)
