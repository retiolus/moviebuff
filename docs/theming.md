# Theming

MovieBuff's interface is drawn in four layers, loaded in this order by
`moviebuff/templates/moviebuff/base.html`:

1. **Bootstrap** (`static/vendor/bootstrap/`), for layout, utilities and the
   base look of forms, buttons and menus.
2. **A theme** (`moviebuff/static/css/themes/moviebuff.css`): nothing but values
   for the design tokens below.
3. **The bridge** (`moviebuff/static/css/bootstrap-bridge.css`), which points
   Bootstrap's own variables and its hard-coded component colours at the
   tokens, so a theme reaches every button, field and menu. A theme never reads
   a `--bs-*` variable the bridge sets: the two would name each other.
4. **The components** (`moviebuff/static/css/app.css` and each app's
   `<app>/static/<app>/*.css`), which never name a colour, a radius or a shadow
   of their own: they read the tokens.

A different look is a different theme file. To replace the default one on a
server, put a `css/themes/moviebuff.css` in a directory listed before the
project's own in `STATICFILES_DIRS`, or edit the file in a fork; nothing else
has to change. A theme must define every token, or the components that read a
missing one fall back to the browser's defaults.

## Light and dark

A theme gives every token a value on `:root` — the light scheme — and restates
the ones that change at night under `[data-bs-theme=dark]`, the attribute
Bootstrap switches its own dark scheme on. Which scheme a page is drawn in is
the member's choice, `UserProfile.appearance` in Settings → Account:

- **Light** or **Dark** is written into the page's `<html>` by the server, so it
  holds with scripting off.
- **Follow my device** (the default, and what a guest gets) is settled by a few
  lines in the `<head>` of `base.html` from `prefers-color-scheme`, before the
  page is drawn, and followed live when the device switches. Without
  scripting the page stays light.

The same lines repaint the browser's bar (`<meta name="theme-color">`) in the
theme's `--mb-surface`, so a theme does not have to say it twice.

## Tokens

All tokens are custom properties on `:root`, prefixed `--mb-`. A token marked
*rgb* has a twin suffixed `-rgb` holding the same colour as a channel triplet
(`79, 70, 229`), which Bootstrap's utilities need to apply their opacities.

### Type

| Token | What it is |
|---|---|
| `--mb-font-sans` | The font stack of the whole interface |
| `--mb-heading-weight`, `--mb-heading-tracking` | Weight and letter-spacing of headings and the brand |

### Surfaces and ink

| Token | What it is |
|---|---|
| `--mb-bg` | The page behind the cards |
| `--mb-surface` (rgb) | Ground of cards, panels, menus, fields and the bars |
| `--mb-surface-sunken` (rgb) | A ground set into a surface: chips, the reply band under a post |
| `--mb-surface-hover` (rgb) | A surface being pointed at, and quiet fills (reply bubbles, blank avatars) |
| `--mb-inverse-surface`, `--mb-inverse-ink` | Ground and text of a pill drawn against the page, such as "a new version is ready" |
| `--mb-ink` (rgb) | Body text |
| `--mb-ink-strong` (rgb) | Names and titles |
| `--mb-ink-muted` | Secondary text: handles, dates, labels (at least 4.5:1 on every surface) |
| `--mb-ink-faint` | Punctuation-weight text: scales, separators, counts of graders |
| `--mb-border` | Rules and outlines |
| `--mb-border-faint` | Card edges and rules inside a card |

### Accent and status

| Token | What it is |
|---|---|
| `--mb-accent` (rgb) | The interface's own colour: primary buttons, focus, the selected tab |
| `--mb-accent-hover`, `--mb-accent-active` | A primary button pointed at and pressed |
| `--mb-accent-contrast` | Text on an accent fill |
| `--mb-focus-ring` | The glow around a focused field |
| `--mb-accent-tint`, `--mb-accent-edge`, `--mb-accent-strong` | Its light fill, its border on that fill, and text on that fill |
| `--mb-link`, `--mb-link-hover` (both rgb) | Links in running text |
| `--mb-success` | A boost that has been made |
| `--mb-danger`, `--mb-danger-ink`, `--mb-danger-contrast` | Errors and a like that has been made; error text; text on a danger fill (counts) |
| `--mb-star`, `--mb-star-empty` | A grade's filled and empty stars |

### Shelves

Each shelf a title can be on has four tokens: `--mb-state-<shelf>` (its glyph),
`-tint` (badge fill), `-edge` (badge border) and `-ink` (badge text, at least
4.5:1 on its tint). The shelves are `watched`, `watching`, `watchlist`,
`dropped` and `untracked`. Gold is never a shelf colour: it belongs to the grade.
Two more sets badge a post that grades or reviews something already finished:
`rating` (a gold of the grade's family) and `review`.

### Shape and depth

| Token | What it is |
|---|---|
| `--mb-radius-sm`, `--mb-radius`, `--mb-radius-lg`, `--mb-radius-pill` | Corners of badges, of controls, of cards, of pills |
| `--mb-shadow-sm`, `--mb-shadow`, `--mb-shadow-lg` | A card resting on the page, a menu over it, a prompt floating above everything |
