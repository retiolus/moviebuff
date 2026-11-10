"""Hashtags the staff hid from this server's pages, and those going around lately."""

from django.contrib import messages
from django.shortcuts import redirect, render
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from ..access import staff_required
from ..forms_spam import HashtagForm
from ..models import Capability
from ..sections import sections_for
from ..selectors_hashtags import hidden_hashtags, used_lately
from ..services.hashtags import hashtag_hide, hashtag_show


@staff_required(Capability.MANAGE_TAXONOMIES)
def moderation_hashtags(request):
    """Show the hidden hashtags and those in use; hide the one typed, or picked from the list."""
    form = HashtagForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        key = form.cleaned_data["name"]
        if hashtag_hide(by=request.user, key=key):
            messages.success(request, _("#%(name)s is hidden now.") % {"name": key})
        else:
            messages.info(request, _("#%(name)s was hidden already.") % {"name": key})
        return redirect("moderation_hashtags")
    return render(
        request,
        "moderation/hashtags.html",
        {
            "sections": sections_for(request.user, "hashtags"),
            "form": form,
            "hidden": hidden_hashtags(),
            "lately": used_lately(),
        },
        status=400 if form.errors else 200,
    )


@staff_required(Capability.MANAGE_TAXONOMIES)
@require_POST
def moderation_hashtag_show(request):
    form = HashtagForm(request.POST)
    if not form.is_valid():
        messages.error(request, _("That is not a hashtag."))
    elif hashtag_show(by=request.user, key=form.cleaned_data["name"]):
        messages.success(
            request, _("#%(name)s is shown again.") % {"name": form.cleaned_data["name"]}
        )
    else:
        messages.info(request, _("#%(name)s was not hidden.") % {"name": form.cleaned_data["name"]})
    return redirect("moderation_hashtags")
