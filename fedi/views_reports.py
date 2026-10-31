"""Reporting an account, or one of its posts, to this server's moderators."""

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404
from django.shortcuts import redirect, render
from django.utils.translation import gettext as _

from fedi.forms import AccountForm, ReportForm
from fedi.selectors import described_account
from fedi.services.reactions import author_of, minted_id
from fedi.services.reports import file_report, reportable_post
from fedi.utils import same_actor
from fedi.utils_actor import actor_of
from fedi.views import safe_next
from fedi.views_blocks import page_of
from moviebuff.throttle import within_rolling_budget

# Reports a member may file in an hour. Far past what anyone reporting in good
# faith files, and short of what would bury the moderators' queue.
REPORTS_PER_HOUR = 20


@login_required
def report(request):
    """Ask what is wrong, then put the account before the moderators."""
    actor = actor_of(request.user)
    form = ReportForm(request.POST if request.method == "POST" else request.GET)
    if actor is None or not form.is_valid():
        raise Http404
    account, posts = _reported(actor, form.cleaned_data)
    who = described_account(account)
    back = safe_next(request) or page_of(who)
    context = {"form": form, "who": who, "posts": posts, "next": back}
    if request.method != "POST":
        return render(request, "fedi/report.html", context)
    if not within_rolling_budget("fedi:report", request.user.pk, REPORTS_PER_HOUR, window=3600):
        messages.error(request, _("That is a lot of reports in an hour. Try again later."))
        return render(request, "fedi/report.html", context, status=429)
    file_report(
        reporter=request.user,
        account=account,
        posts=posts,
        comment=form.cleaned_data["comment"],
        forward=form.cleaned_data["forward"],
    )
    messages.success(
        request,
        _("Thank you. The moderators of %(server)s will look at it.")
        % {"server": settings.ACTIVITYPUB_DOMAIN.removeprefix("https://")},
    )
    return redirect(back)


def _reported(actor, cleaned: dict) -> tuple[str, list[str]]:
    """Return the account reported and the posts it is reported for, or raise ``Http404``.

    A post names its author, so a report of one never takes the account from
    the form: a hidden field cannot be edited into a report of somebody else.
    """
    if cleaned["post"]:
        post = reportable_post(cleaned["post"], reader=actor)
        account = author_of(post) if post is not None else ""
        # As its server spelled it: that server is who reads the address.
        posts = [minted_id(post, cleaned["post"])] if post is not None else []
    else:
        named = AccountForm({"account": cleaned["account"]})
        account = named.cleaned_data["account"] if named.is_valid() else ""
        posts = []
    if not account or same_actor(account, actor.actor_id):
        raise Http404
    return account, posts
