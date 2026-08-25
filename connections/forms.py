"""The two forms a connection needs: what a member lets their server write, and where it is.

Everything else on the Connections panel is a button, and a button has nothing to
validate. These two do. One carries an address this server is about to dial and a
credential it is about to spend, both typed in by somebody whose home network this
one knows nothing about. The other carries four switches, which look like nothing
until you notice that reading them off ``request.POST`` by name is how a field
added to the model later quietly becomes something a POST can set.

It does judge the address, which it once deliberately did not. That earlier
reasoning was sound while the fetch was synchronous: the refusal from
:func:`connectors.jellyfin_connector.safe_base_url` came straight back in the
same request, so a second opinion here would only have been a weaker copy of it.
The fetch runs in a worker now, and a name that resolves nowhere would cost a
member the button, a minute of silence, and a line in a panel they have to come
back to before they learned they had a typo. One resolution inside the request
buys them the answer while they are still looking at the field it belongs to.
The connector resolves again where it actually dials — which is where a name that
changed its mind between the two judgements has to be caught anyway — so this is
the earlier of two, never a replacement for the later one.

What is typed into this is written down for seconds and no longer. The address
and the key go onto the member's own connection row, where a worker picks them up
and wipes the key before it dials; see
:class:`connections.models.MediaServerConnection`. Neither is ever a task
argument, because a task argument is a line in the broker.
"""

from __future__ import annotations

from django import forms
from django.utils.translation import gettext_lazy as _

from connectors.jellyfin_connector import UnreachableServer, safe_base_url


class PullForm(forms.Form):
    """Where a member's own media server is, and what will open its library.

    The user id is the odd field, and optional for a reason. A key made in
    Jellyfin's dashboard already names the account it was made for, so the usual
    case is a member who never learns their own id and never needs to. It is here
    for the other case — an admin key belongs to the whole server rather than to
    one account, and cannot say by itself whose library was meant.
    """

    base_url = forms.CharField(
        label=_("The address of your server"),
        max_length=200,
        strip=True,
        widget=forms.URLInput(
            attrs={"class": "form-control", "placeholder": "https://jellyfin.example.org"}
        ),
    )
    token = forms.CharField(
        label=_("An API key"),
        max_length=200,
        strip=True,
        # Never redrawn into the page it came from: a key that survives a failed
        # attempt sits in the markup of a settings page for as long as it is open.
        widget=forms.PasswordInput(
            attrs={"class": "form-control", "autocomplete": "off"}, render_value=False
        ),
        help_text=_("Made in Jellyfin under Dashboard, then API Keys."),
    )
    remote_user_id = forms.CharField(
        label=_("The account whose library to read"),
        max_length=64,
        required=False,
        strip=True,
        widget=forms.TextInput(attrs={"class": "form-control", "autocomplete": "off"}),
        help_text=_("Leave this empty unless the key belongs to the server rather than to you."),
    )

    def clean_base_url(self):
        """Settle the address here, and hand back the normalised form of it.

        The sentence a refusal carries is the connector's own, in English, and it
        is passed through rather than replaced: only that sentence knows whether
        the address named nothing, pointed inside this network, or was not
        ``https`` at all, and a member can act on each of those differently.

        What comes back is what the connector would have made of the address
        anyway — scheme, host, port and path, without the trailing slash — so
        that what is armed onto the connection is the string the fetch will use
        rather than one it has yet to agree with.
        """
        try:
            return safe_base_url(self.cleaned_data["base_url"])
        except UnreachableServer as error:
            raise forms.ValidationError(str(error)) from error


class SwitchesForm(forms.Form):
    """What a member lets their media server write here, one checkbox each.

    Checkboxes, so the browser sends nothing at all for the ones that are off —
    which is why every field is optional and why the panel is read from what
    arrived rather than from what is missing. Read the other way round, a switch
    could be turned on and never turned off again.

    The fields are named here rather than built off the model, so that a column
    added to the connection later is a decision somebody makes about this form
    and not something a POST silently gains the power to set.
    """

    record_plays = forms.BooleanField(required=False)
    record_marks = forms.BooleanField(required=False)
    record_ratings = forms.BooleanField(required=False)
    record_favourites = forms.BooleanField(required=False)
