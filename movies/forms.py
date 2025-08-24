import datetime

from django import forms
from django.utils import timezone

from .models import Watched, CustomWatchlist


class WatchedForm(forms.ModelForm):
    watched_date = forms.DateField(widget=forms.DateInput(attrs={'type': 'date'}))
    watched_time = forms.TimeField(
        widget=forms.TimeInput(attrs={'type': 'time'}), required=False
    )
    is_rewatch = forms.BooleanField(required=False, label="Mark as rewatch")

    class Meta:
        model = Watched
        fields = ['watched_date', 'watched_time', 'rating', 'review', 'is_rewatch']
        widgets = {
            'rating': forms.NumberInput(attrs={'step': 0.5, 'min': 0, 'max': 5}),
            'review': forms.Textarea(attrs={'maxlength': 500}),
        }

    def save(self, commit=True):
        instance = super().save(commit=False)
        date = self.cleaned_data['watched_date']
        time_val = self.cleaned_data.get('watched_time') or datetime.time(0, 0)
        combined = datetime.datetime.combine(date, time_val)
        instance.watched_date = timezone.make_aware(combined)
        if commit:
            instance.save()
        return instance


class WatchlistForm(forms.Form):
    def __init__(self, *args, **kwargs):
        user = kwargs.pop('user', None)
        super().__init__(*args, **kwargs)

        choices = [('default', 'Default Watchlist')]
        if user:
            custom_watchlists = CustomWatchlist.objects.filter(users=user)
            if custom_watchlists.exists():
                choices.extend(
                    [(watchlist.id, watchlist.name) for watchlist in custom_watchlists]
                )

        choices.append(('new', 'New Custom Watchlist'))

        self.fields['watchlist'] = forms.ChoiceField(
            choices=choices, label="Select Watchlist"
        )
        self.fields['new_watchlist_name'] = forms.CharField(
            max_length=255,
            required=False,
            label="New Watchlist Name",
            widget=forms.TextInput(attrs={'placeholder': 'Enter new watchlist name'}),
        )
        self.fields['new_watchlist_description'] = forms.CharField(
            widget=forms.Textarea(
                attrs={'placeholder': 'Enter new watchlist description'}
            ),
            required=False,
            label="New Watchlist Description",
        )

    def clean(self):
        cleaned_data = super().clean()
        watchlist_choice = cleaned_data.get('watchlist')

        if watchlist_choice == 'new':
            new_watchlist_name = cleaned_data.get('new_watchlist_name')
            if not new_watchlist_name:
                raise forms.ValidationError("New watchlist name is required.")

        return cleaned_data


class ReviewForm(forms.ModelForm):
    rating = forms.TypedChoiceField(
        choices=[("", "---------")] + [(i / 2, f"{i / 2}") for i in range(1, 11)],
        required=False,
        coerce=float,
        widget=forms.Select(attrs={"class": "form-select form-select-sm"}),
    )
    review = forms.CharField(
        max_length=500,
        required=False,
        widget=forms.Textarea(attrs={"class": "form-control", "maxlength": 500}),
    )

    class Meta:
        model = Watched
        fields = ["rating", "review"]

