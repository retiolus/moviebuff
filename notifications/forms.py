"""What a browser is allowed to say about itself."""

from django import forms
from django.utils.translation import gettext_lazy as _

from fedi.utils import is_public_https_url

from .models import PushDevice


class DeviceForm(forms.Form):
    """The address and keys a browser hands over when it asks to be told."""

    endpoint = forms.URLField(max_length=500)
    p256dh = forms.CharField(max_length=255)
    auth = forms.CharField(max_length=255)

    def clean_endpoint(self):
        """Refuse an address that is not a public one on the open internet.

        This field is written by the browser, which is to say by whoever is
        signed in. Without this the send task would dial whatever they typed —
        a machine on this network, a metadata service, the loopback interface —
        once, out of band, and report the answer back through a device's error
        column. It is the same guard the federation puts on a remote actor's
        address, for the same reason.
        """
        endpoint = self.cleaned_data["endpoint"]
        if not is_public_https_url(endpoint):
            raise forms.ValidationError(_("That is not an address this server will write to."))
        return endpoint

    def remember(self, user, *, described_as: str = "") -> PushDevice:
        """Store the browser, or bring what is stored about it up to date.

        Keyed on the address, which is what the browser guarantees is its own
        and hands back unchanged. Somebody signing in on a machine another
        account used takes the row over, because the browser is now theirs.
        """
        device, _created = PushDevice.objects.update_or_create(
            endpoint=self.cleaned_data["endpoint"],
            defaults={
                "user": user,
                "p256dh": self.cleaned_data["p256dh"],
                "auth": self.cleaned_data["auth"],
                "described_as": described_as[:255],
            },
        )
        return device


class ForgetDeviceForm(forms.Form):
    """Which device to stop telling: this one, or one named in the list."""

    endpoint = forms.URLField(max_length=500, required=False)
    device = forms.IntegerField(required=False)

    def clean(self):
        cleaned = super().clean()
        if not cleaned.get("endpoint") and not cleaned.get("device"):
            raise forms.ValidationError(_("Say which device."))
        return cleaned

    def forget(self, user) -> int:
        """Drop it, and only if it is theirs. Returns how many rows went.

        Scoped to the member either way: a row id is not an access control, and
        the address is one anybody could have copied out of their own browser.
        """
        rows = PushDevice.objects.filter(user=user)
        if self.cleaned_data.get("device"):
            rows = rows.filter(pk=self.cleaned_data["device"])
        else:
            rows = rows.filter(endpoint=self.cleaned_data["endpoint"])
        removed, _details = rows.delete()
        return removed
