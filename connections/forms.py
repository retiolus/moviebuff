"""The forms a connection needs: what a member lets their server write, and where it is.

The address and key go on the connection row for a worker to wipe, never a task argument.
"""

from __future__ import annotations

import re

from django import forms
from django.utils.translation import gettext_lazy as _

from connectors.media_server import UnreachableServer, safe_base_url
from moviebuff import refusals

from .browse import safe_browse_url
from .known_services import JELLYFIN


class AddressForm(forms.Form):
    """Where a member's own server is, judged before anything is armed on it.

    On its own it is all that pairing by code needs.
    """

    base_url = forms.CharField(
        label=_("The address of your server"),
        max_length=200,
        strip=True,
        widget=forms.URLInput(
            attrs={"class": "form-control", "placeholder": "https://jellyfin.example.org"}
        ),
    )

    def clean_base_url(self):
        """Settle the address here, and hand back the normalised form of it.

        It is the string the connector would make, so the fetch dials what was judged.
        """
        try:
            return safe_base_url(self.cleaned_data["base_url"])
        except UnreachableServer as error:
            raise forms.ValidationError(refusals.said(error)) from error


class JellyfinPairForm(AddressForm):
    """The address, and nothing else, because a code is what comes back."""


class BrowseAddressForm(forms.Form):
    """Where a member reads their own server, for the link that opens a title there.

    Not a subclass of the fetch form: that refuses plain http and private ranges.
    """

    browse_url = forms.CharField(
        label=_("The address you watch at"),
        max_length=200,
        required=False,
        strip=True,
        widget=forms.TextInput(
            attrs={
                "class": "form-control form-control-sm",
                "autocomplete": "off",
                "placeholder": "http://192.168.1.10:8096",
            }
        ),
        help_text=_(
            "Your server fills this in when you type your code there. Change it if you watch "
            "at another address, or empty it for no link at all."
        ),
    )

    def clean_browse_url(self):
        """Hand back the address as it will be linked to, or refuse it in one sentence."""
        said = self.cleaned_data["browse_url"]
        if not said:
            return ""
        address = safe_browse_url(said)
        if not address:
            raise forms.ValidationError(
                _(
                    "That is not something a browser can open. It has to start with http:// or https://."
                )
            )
        return address


class JellyfinPullForm(AddressForm):
    """Where a member's own Jellyfin is, and what they typed to open its library.

    The user id is optional: an admin key belongs to the whole server and cannot say whose library.
    """

    token = forms.CharField(
        label=_("An API key, or an access token"),
        max_length=200,
        strip=True,
        # Never redrawn into the page it came from: a key would sit in the markup.
        widget=forms.PasswordInput(
            attrs={"class": "form-control", "autocomplete": "off"}, render_value=False
        ),
        # Both named: keys come from a dashboard only an administrator can open, and the server
        # takes an ordinary access token in the same place (what pairing by code fetches).
        help_text=_("Made under Dashboard → API Keys, which only an administrator can open."),
    )
    remote_user_id = forms.CharField(
        label=_("The account whose library to read"),
        max_length=64,
        required=False,
        strip=True,
        widget=forms.TextInput(attrs={"class": "form-control", "autocomplete": "off"}),
        help_text=_("Only for a key belonging to the whole server rather than to you."),
    )


# Kinds that can be asked for a library; one absent has a live half only (browser-authorised, or
# behind a home router) and the panel offers no form.
PULL_FORMS = {JELLYFIN: JellyfinPullForm}

# Kinds that can be paired with a code: a different question from being reachable.
PAIR_FORMS = {JELLYFIN: JellyfinPairForm}


def pair_form_for(service, data=None, *, auto_id=None):
    """Return the form asking where to fetch a code from, or ``None`` for no pairing."""
    return _form_from(PAIR_FORMS, service, data, auto_id=auto_id)


def _form_from(forms_by_key, service, data, *, auto_id=None):
    """Build one of a service's forms, bound or not, with ids of its own."""
    form_class = forms_by_key.get(service.key)
    if form_class is None:
        return None
    extra = {} if auto_id is None else {"auto_id": auto_id}
    return form_class(data, **extra) if data is not None else form_class(**extra)


def pull_form_for(service, data=None, *, auto_id=None):
    """Return the form asking where a member's server is, or ``None`` for no fetch.

    ``auto_id`` stops two forms on a page sharing ``id_base_url``.
    """
    return _form_from(PULL_FORMS, service, data, auto_id=auto_id)


class SwitchesForm(forms.Form):
    """What a member lets their media server write here, one checkbox each.

    Built from :mod:`connections.known_services`, not the model: a POST cannot set other columns.
    """

    def __init__(self, service, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for switch in service.switches:
            self.fields[switch.field] = forms.BooleanField(required=False, label=switch.label)


class _PairsField(forms.Field):
    """An unplaced event and the episode a member says it is, any number of times."""

    widget = forms.MultipleHiddenInput
    _PAIR = re.compile(r"(\d{1,18}):(\d{1,18})")

    def to_python(self, value):
        pairs = []
        for one in value or []:
            matched = self._PAIR.fullmatch(str(one))
            if matched is None:
                raise forms.ValidationError(_("That choice could not be read."))
            pairs.append((int(matched[1]), int(matched[2])))
        return pairs


class ConfirmEpisodesForm(forms.Form):
    """What a member confirmed about the episodes their server reported."""

    pair = _PairsField()
    whole_season = forms.BooleanField(required=False)


class NameTitleForm(forms.Form):
    """The film or series a member picked for something their server reported."""

    tmdb_id = forms.IntegerField(min_value=1, max_value=2_147_483_647)


class FindTitleForm(forms.Form):
    """The words a member looks for a title by."""

    q = forms.CharField(label=_("Title"), max_length=200, strip=True)
