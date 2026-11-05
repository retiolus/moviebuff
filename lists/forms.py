from django import forms
from django.contrib.auth import get_user_model
from django.utils.text import normalize_newlines
from django.utils.translation import gettext_lazy as _

from .models import NOTE_MAX_LENGTH, List, Role, Visibility
from .selectors import blocked_between

NEW_LIST = "new"

VISIBILITY_HELP = {
    Visibility.PUBLIC: _("Anyone, on your profile and wherever lists are shown."),
    Visibility.UNLISTED: _(
        "Anyone with the link or on your profile, and your followers in their feed. Kept "
        "off This server and Every server, and out of search engines. NeoDB shows it as "
        "public."
    ),
    Visibility.FOLLOWERS: _("The accounts that follow you."),
    Visibility.PRIVATE: _("Only you and the people you share it with."),
}


class TypedText(forms.CharField):
    """Text from a textarea, its line breaks one character each, as the browser counted them.

    A browser holds a textarea to its maxlength counting a line break once, then
    submits it as CRLF: counted as sent, a text the browser let through is too long.
    """

    def to_python(self, value):
        return normalize_newlines(super().to_python(value))


class VisibilitySelect(forms.RadioSelect):
    """The four degrees as radio buttons, each saying who it reaches."""

    option_template_name = "lists/components/visibility_option.html"

    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        option = super().create_option(name, value, label, selected, index, subindex, attrs)
        option["help"] = VISIBILITY_HELP.get(value, "")
        return option


def _visibility_field() -> forms.ChoiceField:
    return forms.ChoiceField(
        choices=Visibility.choices,
        initial=Visibility.PUBLIC,
        label=_("Who can see it"),
        widget=VisibilitySelect,
    )


class ListForm(forms.ModelForm):
    """The owner's form: what the list is called, what it is for, who reads it."""

    visibility = _visibility_field()

    class Meta:
        model = List
        fields = ["title", "description", "visibility"]
        labels = {"title": _("Name"), "description": _("What it is for")}
        field_classes = {"description": TypedText}
        widgets = {
            "title": forms.TextInput(attrs={"class": "form-control"}),
            "description": forms.Textarea(attrs={"class": "form-control", "rows": 3}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # A post keeps its audience for life (lists.services._readdressed).
        if "visibility" in self.fields and self.instance.activity_id is not None:
            self.fields["visibility"].help_text = _(
                "Changing it takes the list's post down, with its replies and reactions, "
                "and publishes it again."
            )


class EditorListForm(ListForm):
    """An editor's form: the same, without who reads it, which stays the owner's."""

    class Meta(ListForm.Meta):
        fields = ["title", "description"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        del self.fields["visibility"]


class PickListForm(forms.Form):
    """Put a film or a series on one of the lists the member edits, or on a new one."""

    list = forms.ChoiceField(label=_("Put it on"), widget=forms.RadioSelect)
    title = forms.CharField(
        max_length=List._meta.get_field("title").max_length,
        required=False,
        label=_("Name of the new list"),
        widget=forms.TextInput(
            attrs={"class": "form-control", "placeholder": _("Christmas movies")}
        ),
    )
    description = TypedText(
        max_length=List._meta.get_field("description").max_length,
        required=False,
        label=_("What it is for"),
        help_text=_("Optional."),
        widget=forms.Textarea(attrs={"class": "form-control", "rows": 2}),
    )
    visibility = _visibility_field()

    def __init__(self, *args, lists, holding=(), **kwargs):
        super().__init__(*args, **kwargs)
        self.lists = {str(lst.pk): lst for lst in lists}
        held = {lst.pk for lst in holding}
        choices = [(key, lst.title) for key, lst in self.lists.items() if lst.pk not in held]
        choices.append((NEW_LIST, _("A new list…")))
        self.fields["list"].choices = choices
        self.fields["list"].initial = choices[0][0]

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("list") == NEW_LIST and not cleaned.get("title", "").strip():
            self.add_error("title", _("Give the new list a name."))
        return cleaned

    def options(self):
        """Pair each radio with the list it picks, ``None`` for a new one."""
        return [(radio, self.lists.get(str(radio.data["value"]))) for radio in self["list"]]

    def chosen_list(self) -> List | None:
        """The existing list picked, or ``None`` when a new one is to be made."""
        return self.lists.get(self.cleaned_data["list"])


class ShareForm(forms.Form):
    """Give an account a place on the list."""

    handle = forms.CharField(
        max_length=150,
        label=_("Account"),
        help_text=_("Their username on this server, like @alex."),
        widget=forms.TextInput(
            attrs={"class": "form-control", "autocomplete": "off", "spellcheck": "false"}
        ),
    )
    role = forms.ChoiceField(
        choices=Role.choices,
        initial=Role.VIEWER,
        label=_("They"),
        widget=forms.Select(attrs={"class": "form-select"}),
    )

    def __init__(self, *args, lst, **kwargs):
        super().__init__(*args, **kwargs)
        self.lst = lst

    def clean_handle(self):
        handle = self.cleaned_data["handle"].strip().removeprefix("@")
        if "@" in handle:
            raise forms.ValidationError(
                _("Only accounts on this server can be added for now."), code="remote"
            )
        # The name as typed first: two accounts may differ only by case, and a
        # private list must not go to the wrong one of them. Case is forgiven
        # only when it names a single account.
        accounts = get_user_model().objects.filter(is_active=True)
        user = accounts.filter(username=handle).first()
        if user is None:
            matches = list(accounts.filter(username__iexact=handle)[:2])
            user = matches[0] if len(matches) == 1 else None
        if user is None:
            raise forms.ValidationError(
                _("No account here is called @%(name)s.") % {"name": handle}
            )
        if user.pk == self.lst.owner_id:
            raise forms.ValidationError(_("This list is already yours."))
        if blocked_between(user, self.lst.owner):
            raise forms.ValidationError(
                _("@%(name)s can't be given a place on your lists.") % {"name": user.username}
            )
        return user


class RoleForm(forms.Form):
    role = forms.ChoiceField(choices=Role.choices)


class NoteForm(forms.Form):
    note = TypedText(
        required=False,
        max_length=NOTE_MAX_LENGTH,
        label=_("Note"),
        widget=forms.Textarea(attrs={"class": "form-control form-control-sm", "rows": 2}),
    )
