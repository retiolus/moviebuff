# Theming

MovieBuff's interface is drawn in three layers, loaded in this order by
`moviebuff/templates/moviebuff/base.html`:

1. **Bootstrap** (`static/vendor/bootstrap/`), for layout, utilities and the
   base look of forms, buttons and menus.
2. **A theme** (`moviebuff/static/css/themes/moviebuff.css`): nothing but values
   for the design tokens below.
3. **The components** (`moviebuff/static/css/app.css` and each app's
   `<app>/static/<app>/*.css`), which never name a colour, a radius or a shadow
   of their own: they read the tokens.

A different look is a different theme file. To replace the default one on a
server, put a `css/themes/moviebuff.css` in a directory listed before the
project's own in `STATICFILES_DIRS`, or edit the file in a fork; nothing else
has to change. A theme must define every token, or the components that read a
missing one fall back to the browser's defaults.

## Tokens

All tokens are custom properties on `:root`, prefixed `--mb-`.

### Surfaces and ink

| Token | What it is |
|---|---|
| `--mb-surface` | Ground of cards, panels, menus and fields |
| `--mb-surface-sunken` | A ground set into a surface: chips, the reply band under a post |
| `--mb-surface-hover` | A surface being pointed at, and quiet fills (reply bubbles, blank avatars) |
| `--mb-inverse-surface`, `--mb-inverse-ink` | Ground and text of a pill drawn against the page, such as "a new version is ready" |
| `--mb-ink` | Body text |
| `--mb-ink-strong` | Names and titles |
| `--mb-ink-muted` | Secondary text: handles, dates, labels (at least 4.5:1 on every surface) |
| `--mb-ink-faint` | Punctuation-weight text: scales, separators, counts of graders |
| `--mb-border` | Rules and outlines |
| `--mb-border-faint` | Card edges and rules inside a card |

### Accent and status

| Token | What it is |
|---|---|
| `--mb-accent` | The interface's own colour: focus rings, active controls |
| `--mb-accent-tint`, `--mb-accent-edge`, `--mb-accent-strong` | Its light fill, its border on that fill, and text on that fill |
| `--mb-link`, `--mb-link-hover` | Links in running text |
| `--mb-success` | A boost that has been made |
| `--mb-danger`, `--mb-danger-ink`, `--mb-danger-contrast` | Errors and a like that has been made; error text; text on a danger fill (counts) |
| `--mb-star`, `--mb-star-empty` | A grade's filled and empty stars |

### Shelves

Each shelf a title can be on has four tokens: `--mb-state-<shelf>` (its glyph),
`-tint` (badge fill), `-edge` (badge border) and `-ink` (badge text, at least
4.5:1 on its tint). The shelves are `watched`, `watching`, `watchlist`,
`dropped` and `untracked`. Gold is never a shelf colour: it belongs to the grade.

### Shape and depth

| Token | What it is |
|---|---|
| `--mb-radius-sm`, `--mb-radius`, `--mb-radius-pill` | Corners of badges, of controls, of pills |
| `--mb-shadow-sm`, `--mb-shadow`, `--mb-shadow-lg` | A card resting on the page, a menu over it, a prompt floating above everything |
