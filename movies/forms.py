import datetime

from django import forms
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from .models import CustomWatchlist, Watched

# Half a star at a time, lowest first, so that the star widget reads left to
# right and the arrow keys move through it the way it looks.
RATING_CHOICES = [(f"{half / 2:.1f}", f"{half / 2:.1f}") for half in range(1, 11)]


class WatchedForm(forms.ModelForm):
    # A date input exchanges ISO values whatever the active locale is, so the
    # format is pinned instead of following the translation.
    watched_date = forms.DateField(
        label=_("Watched on"),
        widget=forms.DateInput(
            attrs={'type': 'date', 'class': 'form-control'}, format='%Y-%m-%d'
        ),
        input_formats=['%Y-%m-%d'],
    )
    is_rewatch = forms.BooleanField(
        label=_("I had already watched it"),
        required=False,
        widget=forms.CheckboxInput(attrs={'class': 'form-check-input'}),
    )
    rating = forms.TypedChoiceField(
        label=_("Rating"),
        choices=RATING_CHOICES,
        coerce=float,
        required=False,
        empty_value=None,
    )
    review = forms.CharField(
        label=_("Review"),
        max_length=500,
        required=False,
        help_text=_("Optional, 500 characters at most."),
        widget=forms.Textarea(
            attrs={'class': 'form-control', 'rows': 4, 'maxlength': 500}
        ),
    )

    class Meta:
        model = Watched
        fields = ['watched_date', 'rating', 'review', 'is_rewatch']

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # A ModelForm seeds self.initial from the instance and prefers it over a
        # field's own initial, so the date box is filled here, in local time.
        watched_at = timezone.localtime(self.instance.watched_date) if self.instance.pk else None
        self.initial['watched_date'] = watched_at.date() if watched_at else timezone.localdate()
        if self.instance.pk and self.instance.rating is not None:
            # A rating stored off the half-star scale would check no radio at
            # all, and the next save would silently clear it.
            half_star = min(max(round(self.instance.rating * 2) / 2, 0.5), 5.0)
            self.initial['rating'] = f"{half_star:.1f}"

    def clean(self):
        # The model keeps an aware datetime but nothing ever shows the time, so
        # the form only asks for a day. Editing an entry keeps the time it was
        # stored with rather than dragging it to midnight.
        cleaned = super().clean()
        watched_on = cleaned.get('watched_date')
        if watched_on:
            at = (
                timezone.localtime(self.instance.watched_date).time()
                if self.instance.pk
                else datetime.time()
            )
            cleaned['watched_date'] = timezone.make_aware(
                datetime.datetime.combine(watched_on, at)
            )
        return cleaned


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
