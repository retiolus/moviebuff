"""Forms for what a member sends into the fediverse from a page here."""

import re
from urllib.parse import urlsplit

from django import forms
from django.conf import settings
from django.utils.translation import gettext_lazy as _
from django.utils.translation import pgettext_lazy

from moviebuff.languages import language_form_field

from .audience import Visibility
from .models import (
    NOTE_ID_MAX,
    FediActor,
    FediBlocking,
    FediDomainBlock,
    FediFollower,
    FediRemoteActor,
    host_name,
)
from .services.replies import MAX_REPLY_CHARS


class ReplyForm(forms.Form):
    """One answer to one post.

    ``note_id`` must name a post this server holds: a hidden field cannot send us elsewhere.
    """

    note_id = forms.CharField(max_length=NOTE_ID_MAX, widget=forms.HiddenInput)
    # The answer this one hangs from: a row of ours, which the view checks belongs to the post
    # above.
    parent_reply = forms.IntegerField(required=False, widget=forms.HiddenInput)
    # Checked by the service, which refuses anything wider than what it answers.
    visibility = forms.ChoiceField(
        label=pgettext_lazy("who may read a post", "Who can see it"),
        choices=Visibility.choices,
        required=False,
    )
    content = forms.CharField(
        label=_("Your reply"),
        max_length=MAX_REPLY_CHARS,
        strip=True,
        widget=forms.Textarea(
            attrs={
                "rows": 3,
                "class": "form-control",
                "placeholder": _("Say something back"),
            }
        ),
        error_messages={"required": _("An empty reply says nothing. Write something.")},
    )
    language = language_form_field()


class ReplyDeleteForm(forms.Form):
    """The one answer being taken back.

    Names a row of ours; the service decides from the answer's author whether it is the caller's.
    """

    reply = forms.IntegerField(widget=forms.HiddenInput)


class FollowerForm(forms.Form):
    """The account a member lets go of, named the way its follow is stored."""

    actor_id = forms.CharField(
        max_length=FediFollower._meta.get_field("remote_actor_id").max_length
    )


class FollowAnswerForm(FollowerForm):
    """A request to follow, let in or turned away."""

    answer = forms.ChoiceField(choices=[("accept", "accept"), ("refuse", "refuse")])


class AccountForm(forms.Form):
    """An account a member blocks, mutes, or stops doing either to.

    Only an account this server has heard of; one already blocked or muted can always be let go.
    """

    account = forms.CharField(max_length=FediBlocking._meta.get_field("remote_actor_id").max_length)

    def __init__(self, *args, actor: FediActor | None = None, **kwargs):
        super().__init__(*args, **kwargs)
        self.actor = actor

    def clean_account(self) -> str:
        account = self.cleaned_data["account"]
        held = self.actor is not None and (
            self.actor.blocks.filter(remote_actor_id=account).exists()
            or self.actor.mutes.filter(remote_actor_id=account).exists()
        )
        if not (
            held
            or FediActor.objects.filter(actor_id=account).exists()
            or FediRemoteActor.objects.filter(id=account).exists()
        ):
            raise forms.ValidationError(_("There is no such account here."))
        return account


# Dot-separated labels, ending in a top-level name that is not all digits (RFC 1123, IDNA form).
HOST_NAME = re.compile(
    r"(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9-]*[a-z][a-z0-9-]*"
)


class DomainBlockForm(forms.ModelForm):
    """A server to suspend, limit or refuse the reports of, written however a moderator pastes it.

    The domain is fixed once a block exists: another domain is another block.
    """

    class Meta:
        model = FediDomainBlock
        fields = ["domain", "severity", "reject_reports", "public_comment", "obfuscate", "reason"]
        labels = {
            "domain": _("Server"),
            "severity": _("What it does"),
            "reject_reports": _("Refuse its reports"),
            "public_comment": _("Public comment"),
            "obfuscate": _("Hide part of its name on the About page"),
            "reason": _("Note for the moderators"),
        }
        help_texts = {
            "domain": _("Its name, or any address on it. Its subdomains are blocked with it."),
            "severity": _(
                "Suspend: nothing comes in from it or goes out to it, and every follow across "
                "is cut. Limit: kept off the feeds of whoever does not follow its accounts, "
                "and a follow from it waits for an answer. Neither: only what is ticked below."
            ),
            "reject_reports": _("Reports its moderators send here are dropped."),
            "public_comment": _("Shown beside its name on the About page."),
            "reason": _("Only this server's moderators read it."),
        }
        widgets = {
            "domain": forms.TextInput(attrs={"class": "form-control", "autocomplete": "off"}),
            "severity": forms.RadioSelect(attrs={"class": "form-check-input"}),
            "reject_reports": forms.CheckboxInput(attrs={"class": "form-check-input"}),
            "public_comment": forms.Textarea(attrs={"class": "form-control", "rows": 2}),
            "obfuscate": forms.CheckboxInput(attrs={"class": "form-check-input"}),
            "reason": forms.Textarea(attrs={"class": "form-control", "rows": 3}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.already_blocked = None
        if self.instance.pk:
            self.fields["domain"].disabled = True

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("severity") == FediDomainBlock.Severity.NOOP and not cleaned.get(
            "reject_reports"
        ):
            self.add_error(
                "severity", _("A block that neither suspends nor limits must refuse its reports.")
            )
        return cleaned

    def validate_unique(self):
        # The one unique field is the domain, which clean_domain checks.
        pass

    def clean_domain(self) -> str:
        if self.instance.pk:
            return self.instance.domain
        typed = self.cleaned_data["domain"].strip().lower()
        # Shared block lists write a domain and its subdomains as "*.domain"; a block covers both.
        typed = typed.removeprefix("*.")
        try:
            host = host_name(urlsplit(typed if "//" in typed else f"//{typed}").hostname or "")
        except ValueError as err:
            raise forms.ValidationError(_("That is not a server's name.")) from err
        # A wildcard or obfuscated name would be kept as a block matching no server.
        if not HOST_NAME.fullmatch(host):
            raise forms.ValidationError(_("That is not a server's name."))
        here = host_name(urlsplit(settings.ACTIVITYPUB_DOMAIN).hostname or "")
        if host == here:
            raise forms.ValidationError(_("That is this server."))
        if here.endswith(f".{host}"):
            raise forms.ValidationError(_("This server is under that domain."))
        self.already_blocked = FediDomainBlock.objects.filter(domain=host).first()
        if self.already_blocked is not None:
            raise forms.ValidationError(
                _("This server is already blocked: change its block instead.")
            )
        return host
