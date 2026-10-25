"""Forms for what a member sends into the fediverse from a page here."""

from django import forms
from django.utils.translation import gettext_lazy as _
from django.utils.translation import pgettext_lazy

from .audience import Visibility
from .models import (
    NOTE_ID_MAX,
    REPORT_COMMENT_MAX,
    FediActor,
    FediBlocking,
    FediFollower,
    FediRemoteActor,
    FediReport,
)
from .services.replies import MAX_REPLY_CHARS


class ReplyForm(forms.Form):
    """One answer to one post.

    ``note_id`` names the post being answered; the service behind this refuses
    any that this server does not already hold, so a hidden field cannot be
    edited into an instruction to go and talk to somewhere else.
    """

    note_id = forms.CharField(max_length=NOTE_ID_MAX, widget=forms.HiddenInput)
    # Which answer under that post this one hangs from, when it hangs from one
    # rather than from the post itself. A row of ours and not an address: the
    # view checks the row belongs to the post named above, which is what stops
    # a hidden field being edited into an answer to somebody else's thread.
    parent_reply = forms.IntegerField(required=False, widget=forms.HiddenInput)
    # Who the answer is for. Checked against what it answers by the service
    # behind this form, which refuses anything wider; left out, it is as wide
    # as what it answers.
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


class ReplyDeleteForm(forms.Form):
    """The one answer being taken back.

    Names a row of ours and nothing else; whether it is the caller's to take
    back is the service's to decide, and it decides it from the answer's own
    author rather than from anything sent with this.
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

    Named by its address, and only an account this server has heard of: one of
    ours, or a peer it has already looked up. A field edited to name anything
    else is refused rather than recorded. One ``actor`` already blocks or mutes
    is known enough, even once it is gone, so that it can be let go of.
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


class ReportForm(forms.Form):
    """A report of an account, or of one post and so of the account that wrote it.

    The view checks the post is one the member may report, and the account one
    this server has heard of, before anything is kept.
    """

    account = forms.CharField(
        max_length=FediReport._meta.get_field("account").max_length,
        required=False,
        widget=forms.HiddenInput,
    )
    post = forms.CharField(max_length=NOTE_ID_MAX, required=False, widget=forms.HiddenInput)
    comment = forms.CharField(
        label=_("What is wrong with it?"),
        help_text=_("Optional. Only this server's moderators read it."),
        max_length=REPORT_COMMENT_MAX,
        required=False,
        strip=True,
        widget=forms.Textarea(attrs={"rows": 4}),
    )
    forward = forms.BooleanField(required=False)

    def clean(self):
        cleaned = super().clean()
        if not cleaned.get("account") and not cleaned.get("post"):
            raise forms.ValidationError(_("Nothing was named to report."))
        return cleaned
