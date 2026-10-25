"""Blocking and muting an account, from its page or from the list in Settings.

Each form names the account by its address (:class:`~fedi.forms.AccountForm`),
so the same four answers serve an account of this server and one of any other.
"""

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from fedi.forms import AccountForm
from fedi.selectors import described_account, kept_apart_rows
from fedi.services.blocks import block, mute, unblock, unmute
from fedi.utils_actor import actor_of
from fedi.views import safe_next


def panel(user) -> dict:
    """What the Blocked and muted panel of Settings draws: two lists, and how to undo each row."""
    kept = kept_apart_rows(actor_of(user))
    return {
        "sections": [
            {
                "title": _("Blocked"),
                "rows": kept["blocked"],
                "action": reverse("unblock_account"),
                "undo": _("Unblock"),
                "empty": _("You haven't blocked anyone."),
            },
            {
                "title": _("Muted"),
                "rows": kept["muted"],
                "action": reverse("unmute_account"),
                "undo": _("Unmute"),
                "empty": _("You haven't muted anyone."),
            },
        ]
    }


def _asked(request):
    """Return the member acting and the account named, or raise ``Http404``."""
    actor = actor_of(request.user)
    form = AccountForm(request.POST if request.method == "POST" else request.GET, actor=actor)
    if actor is None or not form.is_valid():
        raise Http404
    return actor, form.cleaned_data["account"]


def _page_of(who: dict) -> str:
    """Where an account is read here, or the list of them when it has no page."""
    if who["is_local"]:
        return reverse("actor", args=[who["username"]])
    if who["actionable"]:
        return reverse("remote_profile", args=[who["host"], who["username"]])
    return f"{reverse('settings')}?tab=blocks"


@login_required
def block_account(request):
    """Ask first, then block.

    A block ends every follow between the two accounts, which nobody gets back by
    unblocking, so it is not something one stray tap does: the page says what
    will happen and the block is the button on it.
    """
    actor, account = _asked(request)
    who = described_account(account)
    back = safe_next(request) or _page_of(who)
    if request.method != "POST":
        return render(request, "fedi/block_confirm.html", {"who": who, "next": back})
    if block(actor, account) is None:
        messages.error(request, _("You can't block yourself."))
    else:
        messages.success(request, _("You blocked %(handle)s.") % {"handle": who["handle"]})
    return redirect(back)


@login_required
@require_POST
def unblock_account(request):
    """Lift a block. The follows it ended stay ended."""
    actor, account = _asked(request)
    who = described_account(account)
    if unblock(actor, account):
        messages.success(request, _("You unblocked %(handle)s.") % {"handle": who["handle"]})
    return redirect(safe_next(request) or _page_of(who))


@login_required
@require_POST
def mute_account(request):
    """Stop hearing from an account, without its knowing."""
    actor, account = _asked(request)
    who = described_account(account)
    if mute(actor, account) is None:
        messages.error(request, _("You can't mute yourself."))
    else:
        messages.success(request, _("You muted %(handle)s.") % {"handle": who["handle"]})
    return redirect(safe_next(request) or _page_of(who))


@login_required
@require_POST
def unmute_account(request):
    """Hear from a muted account again."""
    actor, account = _asked(request)
    who = described_account(account)
    if unmute(actor, account):
        messages.success(request, _("You unmuted %(handle)s.") % {"handle": who["handle"]})
    return redirect(safe_next(request) or _page_of(who))
