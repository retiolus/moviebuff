# Translations

MovieBuff is translated with Django's gettext machinery. Source strings are
written in English; every other language lives in a catalogue under `locale/`.

```
locale/
├── django.pot                    the template — every string, no translations
└── fr/LC_MESSAGES/django.po      one catalogue per language
                   django.mo      compiled, built on deploy, never committed
```

That layout is the one external translation platforms — Weblate, Crowdin,
Pontoon — read without configuration. `django.pot` is committed on purpose: it
is what such a platform uses to open a language nobody has started yet.

## Requirements

GNU gettext supplies `xgettext`, `msgmerge` and `msgfmt`, which the Django
commands call:

```bash
sudo apt install gettext
```

Without it `makemessages` and `compilemessages` both fail. Where it cannot be
installed, `polib` (in `requirements-dev.txt`) compiles a catalogue:

```python
import polib
polib.pofile("locale/fr/LC_MESSAGES/django.po").save_as_mofile(
    "locale/fr/LC_MESSAGES/django.mo"
)
```

That is a stopgap for compiling only. It cannot extract strings from source, so
a catalogue maintained this way drifts from the code — which is exactly how
`locale/fr` came to hold a third of its entries with no source reference.

## Marking a string

In templates, load `i18n` and wrap the text:

```django
{% load i18n %}
{% translate "Watchlist" %}
{% blocktranslate trimmed %}Log the movies you watch.{% endblocktranslate %}
{% blocktranslate trimmed with title=movie.title %}Rate {{ title }}{% endblocktranslate %}
```

In Python, prefer `gettext_lazy` at import time (model fields, form labels,
module-level constants) and `gettext` inside a function:

```python
from django.utils.translation import gettext as _, gettext_lazy, ngettext

messages.success(request, _("Settings saved."))
ngettext("%(count)s film", "%(count)s films", count) % {"count": count}
```

Two rules that save a translator's time:

- **Never build a sentence by concatenation.** `_("Seen on ") + date` cannot be
  reordered into a language that puts the date first. Use a placeholder.
- **Disambiguate a word that carries two meanings** with `pgettext` /
  `{% translate ... context %}`. "Following" is a verb on a button and a noun on
  a tab; French needs *Abonné* and *Abonnements*.

```django
{% translate "Following" context "list of accounts" %}
```

Where the meaning is not obvious from the string alone, leave a note for
translators immediately above it — gettext carries these into the catalogue:

```django
{# Translators: shown when a show has no episodes recorded yet #}
```

## Updating the catalogues

After adding or changing any marked string:

```bash
make messages          # extract into locale/*/LC_MESSAGES/django.po
make compile-messages  # build the .mo the server reads
```

`make messages` fixes the flags that keep catalogues mergeable — read the
`Makefile` for why each one is there. Do not call `makemessages` bare: the
default settings write line numbers into every entry, so a one-line edit
rewrites the whole file and every pending translation conflicts.

`make check-messages` fails when the catalogues no longer match the source. It
belongs in CI.

## Adding a language

1. Add it to `LANGUAGES` in `moviebuff/settings.py`, named in itself
   (`("eu", "Euskara")`), as the other languages are.
2. Create its catalogue: `python manage.py makemessages -l <code>` — or let the
   translation platform create it from `locale/django.pot`.
3. Translate, then `make compile-messages`.

Languages other than French are translated on Codeberg Translate, which reads
and proposes changes on the `dev` branch: they may be partly translated, the
missing strings showing in English. French is kept whole here.

Nothing else has to change: the settings screen and the footer switcher both
read `LANGUAGES`, and `UserProfile.language` takes its choices from the same
list through a callable, so no migration is written. Countries and languages
are not in the catalogue: `moviebuff/iso_names.py` reads their names, already
translated, from ISO's lists as `pycountry` ships them.

## How a language is chosen

In order, first match wins:

1. **The member's stored choice** — `UserProfile.language`, applied by
   `users.middleware.UserLanguageMiddleware`. It follows them to any browser.
2. **The cookie** — `moviebuff_language`, set by the switcher. This is what a
   signed-out visitor gets, and what a member keeps after logging out.
3. **`Accept-Language`** — the browser's own preference.
4. **`LANGUAGE_CODE`** — English, and it is a last resort, not a policy: it
   only decides for a visitor whose browser asked for nothing usable. The
   language this site is read in is the reader's own, settled at (1) to (3);
   step 4 hands back the language the strings are written in rather than pick a
   translation nobody asked for.

A member who never opens the setting stays on (3): the empty stored value means
*no choice*, not a language, so the browser keeps deciding for them.

`UserLanguageMiddleware` runs after `AuthenticationMiddleware`, because only
then is there a member to read a choice from. `LocaleMiddleware` itself sits
between the session and `CommonMiddleware`, where the Django documentation
requires it.

## What is not translated

- ActivityPub payloads. Wire format is data, not interface: `fedi/` builds it
  without `gettext`, so what a remote server receives never depends on who was
  looking at the page. Keep it that way.
- Film and series titles, which come from TMDB in the catalogue's own language.
- Internal invariant messages — the `ValidationError` guarding an impossible
  model state is read by developers, not members.
