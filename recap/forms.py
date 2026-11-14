from django import forms

from .models import Recap


class RecapForm(forms.ModelForm):
    class Meta:
        model = Recap
        fields = ["audience"]
        widgets = {"audience": forms.RadioSelect}
