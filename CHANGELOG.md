# Changelog

What changed from one release to the next, for the people who run a server and
the people who use one. A release is a `vX.Y.Z` tag on `main`; versions follow
[Semantic Versioning](https://semver.org), and while they start with 0 any
release may change the schema or the wire format — **Upgrading** says what that
asks of a server. The format follows [Keep a Changelog](https://keepachangelog.com).

## Unreleased

### Added

- A film review can be marked as a spoiler, as a series review can: it is folded
  behind a warning for every other reader, here and on other servers.
- Every page credits TMDB in its footer, as TMDB's terms of use require.
- A page of MovieBuff left open in a background tab plays a short sound when
  a notification arrives, for the kinds you have chosen to be interrupted for.
  Settings › Notifications turns it off, or picks one of four sounds and plays
  it for you to hear.
- A season's and an episode's page have a Where to watch row of their own:
  your Jellyfin first, opened at that season or episode, then the services
  that carry the series. More at lists catalogues only: a series gains
  Wikidata, TVmaze, Trakt, AlloCiné, MyAnimeList and AniList, a season Trakt
  and its anime numbers, an episode Trakt, each wherever the number there is
  known.
- A viewing logged by hand from more than 30 days ago, or dated to a month or
  a year, can be sent to your followers: tick Send to my followers under its
  date. Left unticked, it stays on your page without reaching their feeds, as
  before.

### Changed

- An import never files a series you finished as dropped, and leaves out the
  grade of a series or season you have not finished, saying so on the result.
- An account's page gathers Mute, Block… and Report… in a ⋯ menu beside Follow,
  where moderators also find the way to that account's moderation page; your
  own page loses its Moderation button, which stays in the account menu. Every
  list of accounts draws each one alike, picture always shown, with a Follow
  button in the search for `@someone` too, which no longer counts followers.
- A push notification waits half a minute, and is not sent if by then you
  have MovieBuff open in front of you, on any device, or have read it.
- An account without a picture shows the MovieBuff mark in grey instead of a
  blank face, and other servers show it too: Mastodon and the rest no longer
  put their own default on a member of MovieBuff. An account elsewhere without
  a picture shows the Fediverse's mark, or MovieBuff's when its server runs it.
  The top bar keeps a person's outline for the member's own account, so it is
  not taken for the site's logo.
- Import and Connections start from one tile per service, each leading to
  one simple page.
- A finished import still lists what it added and what was already there.
- The sign-up page is shorter, and a new username takes up to 30 letters,
  digits and underscores.

### Fixed

- An episode you took off watched stays off when an import that lists it runs
  again.
- The import review pages are as wide as the rest of the site and lead back to
  their service.
- When your Jellyfin cannot be reached or refuses, you are told why and what to
  do in your own language.

### Upgrading

- Run `manage.py announce_default_avatars` once (`--dry-run` names who first),
  so that the followers of members without a picture are sent the profile that
  now carries the MovieBuff mark.

## 0.1.2 — 2026-11-13

### Added

- Every film and series is looked up on Wikidata by its TMDB number, and every
  identifier its item carries is kept: Wikidata's own, IMDb, TheTVDB, TVmaze,
  Letterboxd, AlloCiné, Douban, Bangumi, Rotten Tomatoes, Metacritic, Trakt,
  MyAnimeList, AniList, AniDB, Kitsu, and the hundred-odd others, so any one of
  them names the title here. Other servers are sent the ones with an address.

### Changed

- The notifications count is refreshed every 15 seconds while a page is open,
  and as soon as you come back to its tab. On the notifications page, what
  arrives while you are at the top of the list takes its place there on its
  own; further down, a button still offers it.
- An identifier learnt only from another server is still used to recognise a
  title here, but is no longer passed on to other servers: catalogues such as
  NeoDB file titles by these, and one server's mistake would become ours.
- A visitor who is not signed in no longer makes this server ask anything of
  another one: no call to TMDB, to a ratings source or to another server of
  the Fediverse. Their search and suggestions find the titles, people and
  accounts held here; a title, a person or an account the server does not hold
  yet opens after signing in; a person's page shows the filmography a member
  had read that day in the visitor's language, or else the titles held here.
  Those pages say, in one line, that logging in shows everything.
- The server answers `/robots.txt`: crawlers gathering pages for AI models are
  kept off the whole site, and every crawler off people's pages and the links
  that open a title by its TMDB number.
- The day a viewing was watched on is written and read in figures, in the
  order of the country set in Settings: 13/11/2026, 11/2026 or 2026, and
  11/13/2026 in the United States.
- The trail at the top of a page is drawn only where the page sits under
  another one: a season under its series, an episode under its season, a form
  under its title, a list under its owner's lists, a page of the settings or
  of the moderation area. A film, a series, a person, an account or a post has
  none, and no trail starts at Search any more.
- On the page of a post from another server, the note above its replies is one
  line, "Partial conversation · View on server.example ↗", leading to the
  original.
- The database is smaller and writing credits cheaper: four indexes on credits,
  and one on answers, repeated an index already there (about a tenth of a
  server that has read many credits).

### Fixed

- The moderation area quotes a post as its author wrote it: an apostrophe or
  an ampersand no longer shows as `&#x27;` or `&amp;`, and paragraphs keep a
  space between them.
- So do the notifications, in the list and in a push, the answers and mentions
  already received included.
- A strip of tabs too long for the screen, as in the moderation area, the
  notifications or a profile on a phone, fades at the edge where more tabs
  lie and has an arrow there to scroll on, so they are reached with a mouse
  too; the tab being read is scrolled into view.
- The account menu in the bar opens without JavaScript, so Settings, the
  moderation area and Logout are reached with scripting off too.
- Push notifications reach devices again when `WEBPUSH_CONTACT` is an address
  push services refuse, such as a web page with a path: the server's own
  address is given instead, and `manage.py check` says so.
- The calendar button beside the day a viewing was watched on opens wherever
  it is pressed, and from the keyboard.
- A season watched one episode an evening now reaches NeoDB and other
  catalogues: each episode's post is filed there under its season, under way
  from the first episode and seen once every episode is. A grade or a review
  of a single episode still stays off them.
- A search beginning with `@` finds the accounts the same words find without
  it, by name as well as by handle and among every account the server knows,
  an account that follows or is followed by a member included, listed whole
  with the exact handle first. A full handle such as
  `@alice@example.social` is asked of its server whenever that very account is
  not known yet, even when a namesake there is.
- Grading or reviewing a season or a series whose every episode you had
  already watched no longer logs it as watched that day: the date offered is
  the day of its last episode, and the post says you rated it rather than
  that you finished it.
- "Up to" beside the accounts you follow, on a series' season and episode
  pages, counts how far they have got into the whole series rather than into
  that season, which made somebody in season three look stuck in season one.
- A film TMDB has no budget, runtime or IMDb number for is no longer
  read from TMDB again at every visit, nor a season at every visit when TMDB
  lists no episodes for it: once a day for a film, once an hour for a season.
- Drawing a post about a film TMDB has no summary or poster for no longer asks
  TMDB about the film, once per card, every time a feed is shown.

### Upgrading

From 0.1.1, as `moviebuff`:

```bash
cd /home/moviebuff/moviebuff
sudo -u postgres pg_dump moviebuff | gzip > ~/moviebuff-$(date +%Y%m%d-%H%M%S).sql.gz
git fetch --tags origin
git checkout v0.1.2
sed -i '/^FEDI_DISCOVER_RATELIMIT=/d' .env
venv/bin/pip install -r requirements.txt
venv/bin/python manage.py migrate --noinput
venv/bin/python manage.py fetch_frontend_assets
venv/bin/python manage.py collectstatic --noinput
venv/bin/python manage.py compilemessages --ignore=venv
venv/bin/python manage.py remember_follow_accounts
venv/bin/python manage.py check --deploy
sudo systemctl try-restart 'moviebuff*.service'
```

- The last line restarts every MovieBuff service that runs, beat included,
  which now looks titles up on Wikidata each night.
- `migrate` drops five duplicate indexes and holds the credits table for a few
  seconds.
- `remember_follow_accounts` lets the account search find the accounts that
  follow or are followed by a member and that this server never read.
- `check --deploy` says whether `WEBPUSH_CONTACT` is an address push services
  refuse; left empty, the server's own address is given.

## 0.1.1 — 2026-11-12

### Changed

- A new logo: a film reel whose holes are linked like the servers of the
  Fediverse, with its film unrolling towards you. It is the browser tab's icon,
  the installed app's, the launch screen's and the site header's, drawn in amber
  on the dark theme and in night blue on the light one.

### Fixed

- Mail sent through a mail server on the same machine no longer fails its
  certificate check when the certificate carries the public domain:
  `EMAIL_TLS_SERVER_NAME` names that domain, and the certificate is still
  checked in full.
- A review from another server that its author put a warning over is folded
  under that warning on the film's or the series' page, as it already was in
  the feeds. Reviews already received get their warning back when the server
  migrates.

## 0.1.0 — 2026-11-10

The first release. MovieBuff has run at moviebuff.social since 2025; what it
does by now is described in [docs/features.md](docs/features.md).

### Added

- Cast and crew on every film, series, season and episode, and a page for each
  person with their biography and a filmography sorted and filtered like a shelf.
- The search finds actors, directors and writers as well as titles.
- Genres are named in the reader's language.
- Catalogue servers such as NeoDB are told a title's directors, writers and
  lead actors.
- Every page says which version of MovieBuff serves it, in its footer beside a
  link to the source code, and NodeInfo says it to other servers: the release,
  or how many commits past it and which one.

### Upgrading

- `MOVIEBUFF_VERSION` is no longer read: the version comes from Git. Delete the
  line from `.env`. A server installed from a release archive rather than a
  clone reads it from `moviebuff/VERSION`, which the archive fills in.
- Titles already held get their cast and crew the first time their page is
  opened after a day: there is nothing to run.
