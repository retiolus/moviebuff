# Translations

## Translating

Pick your language on [Codeberg Translate](https://translate.codeberg.org/engage/moviebuff/). No Git
needed. Untranslated strings show in English.

## Marking strings in the code

Source strings are in English. In templates:

```django
{% load i18n %}
{% translate "Watchlist" %}
{% blocktranslate trimmed with title=movie.title %}Rate {{ title }}{% endblocktranslate %}
```

In Python, `gettext_lazy` at import time (model fields, form labels) and `gettext` inside a function:

```python
from django.utils.translation import gettext as _, ngettext

messages.success(request, _("Settings saved."))
ngettext("%(count)s movie", "%(count)s movies", count) % {"count": count}
```

- Never build a sentence by concatenation (`_("Seen on ") + date`): use a placeholder.
- Give a word with two meanings a context: `{% translate "Following" context "list of accounts" %}`.
- Leave a note above a string that is unclear on its own: `{# Translators: … #}`.
- ActivityPub payloads are never translated.

## Updating the catalogues

Needs GNU gettext (`sudo apt install gettext`). After changing a marked string:

```bash
make messages          # update locale/*/LC_MESSAGES/django.po
make compile-messages  # build the .mo files the server reads
```

Never run a bare `makemessages`: it rewrites every entry and conflicts with the translations
waiting on Codeberg Translate. `make check-messages` fails when the catalogues no longer match the
code.

## Adding a language

1. Add it to `LANGUAGES` in `moviebuff/settings.py`, named in its own language (`("eu", "Euskara")`).
2. Create its catalogue: `python manage.py makemessages -l <code>`, or let Codeberg Translate do it.
3. Translate, then `make compile-messages`.

Nothing else changes: the language menus read `LANGUAGES`, without a migration.

## Which language a page is shown in

1. The member's choice in Settings.
2. The language picked in the footer (a cookie), for visitors.
3. The browser's language.
4. English.
