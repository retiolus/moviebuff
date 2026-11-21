"""Members of this server, for whoever moderates them: the list, one account, what is decided."""

from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from moviebuff.pagination import page_of, paged_render
from users.models import HIDDEN_RESTRICTIONS, SUSPENSION_GRACE, Restriction, get_or_create_profile
from users.two_factor import has_two_factor

from ..access import can, staff_required
from ..forms_decisions import DecisionForm
from ..forms_reports import NoteForm
from ..models import Capability, DecisionKind
from ..sections import sections_for
from ..selectors_members import (
    MEMBER_SORTS,
    MEMBER_STATES,
    OWNER,
    actor_id_of,
    decisions_of,
    entry_description,
    entry_found,
    entry_label,
    latest_entries,
    member_figures,
    member_history,
    member_list,
    member_of,
    notes_on,
    open_reports_about_member,
    removable,
    restriction_of,
    role_choices,
)
from ..services.local_accounts import (
    EraseRefused,
    MemberLeaving,
    NothingToRemove,
    entry_remove,
    may_act_on,
    member_decide,
    member_erase,
    member_note_add,
    member_two_factor_off,
)
from .choices import one_of
from .log import shown
from .standing import drawn

PER_PAGE = 50
SEARCH_MAX = 200
DECISIONS = (
    DecisionKind.WARN,
    DecisionKind.LIMIT,
    DecisionKind.FREEZE,
    DecisionKind.SUSPEND,
    DecisionKind.LIFT,
)


def member_accounts(request):
    """The members of this server, narrowed by standing, role and name, in the order asked."""
    state = one_of(request, "state", MEMBER_STATES)
    # A NUL is no text anybody typed, and PostgreSQL refuses it in a query.
    words = request.GET.get("q", "").replace("\x00", "").strip()[:SEARCH_MAX]
    roles = role_choices()
    role = one_of(request, "role", {OWNER, *(pk for pk, _name in roles)})
    sort = one_of(request, "sort", MEMBER_SORTS, "joined")
    members = member_list(state=state, words=words, role=role, sort=sort)
    page, next_page_url = page_of(request, members, PER_PAGE)
    return paged_render(
        request,
        "moderation/local_accounts.html",
        "moderation/partials/local_account_rows.html",
        {
            "sections": sections_for(request.user, "accounts"),
            "scope": "local",
            "may_local": True,
            "may_remote": can(request.user, Capability.MANAGE_FEDERATION),
            "rows": page.object_list,
            "next_page_url": next_page_url,
            "state": state,
            "words": words,
            "roles": roles,
            "role": role,
            "sort": sort,
        },
    )


def _member(username: str):
    member = member_of(username)
    if member is None:
        raise Http404
    return member


def _page_url(member, anchor: str = "") -> str:
    return reverse("moderation_local_account", args=[member.username]) + anchor


def _may_act_or_refuse(request, member, capability: str = Capability.MANAGE_USERS) -> None:
    """Refuse, as 403, what is aimed at oneself, a superuser or somebody of at least one's rank."""
    if not may_act_on(request.user, member, capability):
        raise PermissionDenied


@staff_required(Capability.MANAGE_USERS)
def moderation_local_account(request, username):
    return _account_page(request, _member(username))


def _account_page(request, member, *, note_form=None):
    restriction = restriction_of(member)
    profile = get_or_create_profile(member)
    reports_open = open_reports_about_member(member)
    return render(
        request,
        "moderation/local_account.html",
        {
            "member": member,
            "actor_id": actor_id_of(member),
            "restriction": restriction,
            "ends_at": profile.restriction_ends_at if restriction else None,
            "figures": member_figures(member),
            "open_reports": reports_open,
            "decisions": [drawn(decision) for decision in decisions_of(member)],
            "notes": list(notes_on(member)),
            "note_form": note_form or NoteForm(),
            "entries": latest_entries(member),
            "history": [shown(line) for line in member_history(member)],
            "may_act": may_act_on(request.user, member),
            "may_erase": restriction in HIDDEN_RESTRICTIONS
            and may_act_on(request.user, member, Capability.DELETE_USER_DATA),
            "two_factor_on": has_two_factor(member),
            "may_open_reports": can(request.user, Capability.MANAGE_REPORTS),
            "may_open_appeals": can(request.user, Capability.MANAGE_APPEALS),
            "staff": True,
            "unread": set(),
        },
        status=400 if note_form is not None else 200,
    )


@staff_required(Capability.MANAGE_USERS)
def moderation_local_decide(request, username, kind):
    """Warn, limit, freeze, suspend a member or let them back, with what they are told of it."""
    if kind not in DECISIONS:
        raise Http404
    member = _member(username)
    _may_act_or_refuse(request, member)
    if kind == DecisionKind.LIFT and not restriction_of(member):
        raise Http404
    if kind != DecisionKind.WARN and restriction_of(member) == Restriction.LEAVING:
        messages.error(request, leaving_refusal())
        return redirect(_page_url(member))
    form = DecisionForm(request.POST if request.method == "POST" else None, kind=kind)
    if request.method == "POST" and form.is_valid():
        said = {
            DecisionKind.WARN: _("The warning is recorded, and the member is told."),
            DecisionKind.LIMIT: _("The account is limited, and the member is told."),
            DecisionKind.FREEZE: _("The account is frozen, and the member is told."),
            DecisionKind.SUSPEND: _("The account is suspended, and the member is told."),
            DecisionKind.LIFT: _("The restriction is lifted, and the member is told."),
        }
        nothing = {
            DecisionKind.LIMIT: _("Nothing changed: the account was already limited that way."),
            DecisionKind.FREEZE: _("Nothing changed: the account was already frozen that way."),
            DecisionKind.SUSPEND: _("Nothing changed: the account is already suspended."),
            DecisionKind.LIFT: _("Nothing changed: the account was not restricted."),
        }
        try:
            decision = member_decide(
                by=request.user,
                user=member,
                kind=kind,
                reason=form.cleaned_data["reason"],
                rules=form.cleaned_data.get("rules", ()),
                ends_at=form.ends_at,
            )
        except MemberLeaving:
            messages.error(request, leaving_refusal())
            return redirect(_page_url(member))
        if decision is None:
            messages.info(request, nothing[kind])
        else:
            messages.success(request, said[kind])
        return redirect(_page_url(member))
    return render(
        request,
        "moderation/local_decide.html",
        {
            "member": member,
            "kind": kind,
            "form": form,
            "grace_days": SUSPENSION_GRACE.days,
            "replaces_limit": kind in (DecisionKind.FREEZE, DecisionKind.SUSPEND)
            and restriction_of(member) == Restriction.LIMITED,
        },
        status=400 if form.errors else 200,
    )


def leaving_refusal() -> str:
    """What a moderator is told when a decision is refused because the member is leaving."""
    return _(
        "This member asked for their account to be erased: it is hidden until then, and only "
        "they can call it off. Erase it now if it must go sooner."
    )


@staff_required(Capability.MANAGE_USERS)
def moderation_local_entry_remove(request, username):
    """Take the post of one entry of the member down, or only its review, and tell them which."""
    member = _member(username)
    _may_act_or_refuse(request, member)
    asked = request.POST if request.method == "POST" else request.GET
    found = entry_found(member, asked.get("entry", ""))
    review_only = asked.get("what") == "review"
    if found is None or not removable(*found, review_only=review_only):
        raise Http404
    kind, entry = found
    decision_kind = DecisionKind.REVIEW if review_only else DecisionKind.REMOVE
    form = DecisionForm(request.POST if request.method == "POST" else None, kind=decision_kind)
    if request.method == "POST" and form.is_valid():
        try:
            entry_remove(
                by=request.user,
                user=member,
                kind=kind,
                entry=entry,
                reason=form.cleaned_data["reason"],
                rules=form.cleaned_data.get("rules", ()),
                review_only=review_only,
            )
        except NothingToRemove as gone:
            raise Http404 from gone
        messages.success(request, _("Removed, and the member is told which entry."))
        return redirect(_page_url(member, "#entries"))
    described = entry_description(kind, entry)
    return render(
        request,
        "moderation/local_decide.html",
        {
            "member": member,
            "kind": decision_kind,
            "form": form,
            "entry": described,
            "entry_ref": f"{kind}:{entry.pk}",
            "entry_label": entry_label(kind),
        },
        status=400 if form.errors else 200,
    )


@staff_required(Capability.MANAGE_USERS)
@require_POST
def moderation_local_two_factor_off(request, username):
    member = _member(username)
    _may_act_or_refuse(request, member)
    if member_two_factor_off(by=request.user, user=member):
        messages.success(request, _("Two-step sign-in is turned off for this member."))
    else:
        messages.info(request, _("Two-step sign-in was not on."))
    return redirect(_page_url(member))


@staff_required(Capability.DELETE_USER_DATA)
def moderation_local_erase(request, username):
    """Erase a suspended or leaving account now, rather than when its time runs out."""
    member = _member(username)
    _may_act_or_refuse(request, member, Capability.DELETE_USER_DATA)
    if restriction_of(member) not in HIDDEN_RESTRICTIONS:
        raise Http404
    if request.method == "POST":
        name = member.get_username()
        try:
            member_erase(by=request.user, user=member)
        except EraseRefused:
            messages.error(request, _("Only a suspended or leaving account can be erased."))
            return redirect(_page_url(member))
        messages.success(
            request, _("The account of %(name)s is erased, with what it posted.") % {"name": name}
        )
        return redirect(f"{reverse('moderation_accounts')}?scope=local")
    return render(
        request,
        "moderation/local_erase.html",
        {"member": member, "figures": member_figures(member)},
    )


@staff_required(Capability.MANAGE_USERS)
@require_POST
def moderation_local_note(request, username):
    member = _member(username)
    _may_act_or_refuse(request, member)
    form = NoteForm(request.POST)
    if not form.is_valid():
        return _account_page(request, member, note_form=form)
    member_note_add(by=request.user, user=member, text=form.cleaned_data["text"])
    messages.success(request, _("Note added."))
    return redirect(_page_url(member, "#notes"))
