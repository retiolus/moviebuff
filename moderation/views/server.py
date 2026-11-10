"""What the staff writes on the server's behalf: its rules, its About page and its policies."""

from django.contrib import messages
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.utils.translation import get_language
from django.utils.translation import gettext as _
from django.views.decorators.http import require_POST

from ..access import staff_required
from ..forms import InstanceForm, RuleForm
from ..models import Capability, ServerRule
from ..sections import sections_for
from ..selectors import active_rules, instance_info
from ..services.instance import (
    INSTANCE_FIELDS,
    instance_update,
    rule_create,
    rule_move,
    rule_retire,
    rule_update,
)


def _active_rule(rule_id) -> ServerRule:
    return get_object_or_404(ServerRule, pk=rule_id, retired_at__isnull=True)


@staff_required(Capability.MANAGE_RULES)
def moderation_rules(request):
    form = RuleForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        rule_create(by=request.user, **form.cleaned_data)
        messages.success(request, _("Rule added."))
        return redirect("moderation_rules")
    return render(
        request,
        "moderation/rules.html",
        {"sections": sections_for(request.user, "rules"), "rules": active_rules(), "form": form},
        status=400 if form.errors else 200,
    )


@staff_required(Capability.MANAGE_RULES)
def moderation_rule(request, rule_id):
    rule = _active_rule(rule_id)
    initial = {"text": rule.text, "hint": rule.hint}
    form = RuleForm(request.POST or None, initial=initial)
    if request.method == "POST" and form.is_valid():
        rule_update(by=request.user, rule=rule, **form.cleaned_data)
        messages.success(request, _("Rule saved."))
        return redirect("moderation_rules")
    return render(
        request,
        "moderation/rule_form.html",
        {"rule": rule, "form": form},
        status=400 if form.errors else 200,
    )


@staff_required(Capability.MANAGE_RULES)
@require_POST
def moderation_rule_move(request, rule_id):
    direction = request.POST.get("direction")
    if direction not in ("up", "down"):
        raise Http404
    rule_move(by=request.user, rule=_active_rule(rule_id), up=direction == "up")
    return redirect("moderation_rules")


@staff_required(Capability.MANAGE_RULES)
def moderation_rule_retire(request, rule_id):
    rule = _active_rule(rule_id)
    if request.method == "POST":
        rule_retire(by=request.user, rule=rule)
        messages.success(request, _("Rule retired."))
        return redirect("moderation_rules")
    return render(request, "moderation/rule_retire.html", {"rule": rule})


def _privacy_draft() -> dict:
    """MovieBuff's draft of a privacy policy, in the language the page is read in.

    What the software keeps, and for how long. A server whose staff reads the
    pages in another language than these two starts from the English one.
    """
    language = "fr" if (get_language() or "").startswith("fr") else "en"
    return {"privacy": render_to_string(f"moderation/privacy_draft.{language}.txt").strip()}


@staff_required(Capability.MANAGE_RULES)
def moderation_about(request):
    info = instance_info()
    if request.method == "POST":
        form = InstanceForm(request.POST)
        if form.is_valid():
            instance_update(by=request.user, **form.cleaned_data)
            messages.success(request, _("About page saved."))
            return redirect("moderation_about")
    else:
        initial = {name: getattr(info, name) for name in INSTANCE_FIELDS}
        drafting = request.GET.get("privacy") == "draft"
        if drafting:
            initial.update(_privacy_draft())
        form = InstanceForm(initial=initial)
    return render(
        request,
        "moderation/about_form.html",
        {
            "sections": sections_for(request.user, "about"),
            "form": form,
            "info": info,
            "drafting": request.GET.get("privacy") == "draft",
        },
        status=400 if form.errors else 200,
    )
