"""Forms for what a member sends into the fediverse from a page here."""

from django import forms
from django.utils.translation import gettext_lazy as _
from django.utils.translation import pgettext_lazy

from .audience import Visibility
from .models import NOTE_ID_MAX, FediFollower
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
