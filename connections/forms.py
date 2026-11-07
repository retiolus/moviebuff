"""The forms a connection needs: what a member lets their server write, and where it is.

Everything else on the Connections panel is a button, and a button has nothing to
validate. These do. One carries an address this server is about to dial and a
credential it is about to spend, both typed in by somebody whose home network this
one knows nothing about. The other carries the switches, which look like nothing
until you notice that reading them off ``request.POST`` by name is how a field
added to the model later quietly becomes something a POST can set.

Both are asked for by kind rather than by name, because the questions are the
server's and not this panel's. A member connecting something that is authorised
by being sent to it and sent back is asked for no address and no key at all, and
a member connecting something that cannot be dialled from here is asked nothing
— :func:`pull_form_for` answering ``None`` is how the panel learns there is no
library to go and fetch, so a kind that grows one is a class and an entry here
rather than a condition in the template.

The address is judged here, which it once deliberately was not. That earlier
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

import re

from django import forms
from django.utils.translation import gettext_lazy as _

from connectors.jellyfin_connector import UnreachableServer, safe_base_url

from .browse import safe_browse_url
from .known_services import JELLYFIN


class AddressForm(forms.Form):
    """Where a member's own server is, judged before anything is armed on it.

    On its own it is the whole of what pairing by code needs: the member types an
    address and their server does the rest. Everything asked for beyond this
    belongs to the road where somebody has to produce a credential by hand, which
    is the subclass below.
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


class JellyfinPairForm(AddressForm):
    """The address, and nothing else, because a code is what comes back.

    Its own class rather than the base form used directly, so that a kind of
    server whose pairing needs a second answer has somewhere to put it without
    disturbing the road that does not.
    """


class BrowseAddressForm(forms.Form):
    """Where a member reads their own server, for the link that opens a title there.

    Not a subclass of the form above, and the inheritance would have been the
    mistake: that one judges an address this server is about to dial from a public
    VPS, and refuses everything a home network is made of — plain http, a name no
    resolver outside the house knows, an address in a private range. All three are
    what a member types here, because this address is where their *browser* goes.
    The two questions look alike and share not one answer.

    Empty is a real answer rather than a mistake. It is how a member says they
    want no such link, and how somebody who reads their server at an address that
    has since changed clears what their plugin filled in.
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

    The wording is this server's and not the panel's, which is the point of the
    class existing rather than one form with the brand interpolated into it: what
    a member is asked for here lives in a place only Jellyfin's own documentation
    names — and, as the help text now says out loud, in a place most members
    cannot reach at all.

    The user id is the odd field, and optional for a reason. A key made in
    Jellyfin's dashboard already names the account it was made for, so the usual
    case is a member who never learns their own id and never needs to. It is here
    for the other case — an admin key belongs to the whole server rather than to
    one account, and cannot say by itself whose library was meant.
    """

    token = forms.CharField(
        label=_("An API key, or an access token"),
        max_length=200,
        strip=True,
        # Never redrawn into the page it came from: a key that survives a failed
        # attempt sits in the markup of a settings page for as long as it is open.
        widget=forms.PasswordInput(
            attrs={"class": "form-control", "autocomplete": "off"}, render_value=False
        ),
        # Both named, because the first is out of most members' reach. Keys are
        # made on a dashboard only an administrator of that Jellyfin can open, so
        # anybody watching on somebody else's server has no way to make one and
        # no way to be given one that is only theirs. The server takes an ordinary
        # access token in exactly the same place, which is what pairing by code
        # above fetches for them.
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


# Which kinds of server can be asked for a library, and what a member is asked in
# order to ask them. A kind absent from here is one this server cannot fetch
# from, which is a real state and not an oversight: something authorised through
# a browser, or something behind a home router with no way in, has a live half
# and no other. The panel reads the absence and offers no form.
PULL_FORMS = {JELLYFIN: JellyfinPullForm}

# Which kinds can be paired with a code instead. Kept apart from the list above
# because the two are genuinely different questions — a server may be reachable
# and still have no way to hand out a credential without an administrator, and
# one may hand them out freely and refuse to be read from at all.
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

    ``data`` bound where a POST is being read and left off where the panel is
    merely drawing an empty one, so that one caller does not have to remember
    which of the two shapes a form class wants.

    ``auto_id`` is how two of these stay apart on one page. Each sits in its own
    ``<form>``, so the field *names* never meet — but the ids do, and a second
    ``id_base_url`` on the page is a label that focuses the first server's field
    when a member clicks the second server's. Callers pass a pattern carrying the
    connection's own number; the names are left alone, because they are what the
    view reads.
    """
    return _form_from(PULL_FORMS, service, data, auto_id=auto_id)


class SwitchesForm(forms.Form):
    """What a member lets their media server write here, one checkbox each.

    Checkboxes, so the browser sends nothing at all for the ones that are off —
    which is why every field is optional and why the panel is read from what
    arrived rather than from what is missing. Read the other way round, a switch
    could be turned on and never turned off again.

    The fields are built from the service's own list in
    :mod:`connections.known_services` rather than off the model, and that keeps
    the property the fixed list here used to have: that list is written by hand
    too, so a column added to :class:`connections.models.MediaServerConnection`
    later is a decision somebody makes about a kind of server and not something a
    POST silently gains the power to set. It also stops a server being offered a
    switch it can say nothing about — a kind that never reports a rating has no
    ratings line to draw, and one drawn anyway would govern nothing while
    promising to.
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
