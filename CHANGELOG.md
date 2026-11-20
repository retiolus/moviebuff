# Changelog

## Unreleased

### Added

- The staff is alerted, under the notifications' Server tab and on their
  devices, to a new report, a sign-up waiting for approval, an appeal, a
  mention held as possible spam and a member who joined without approval —
  each only to whoever's role may deal with it. Every alert has its switch in
  Settings › Notifications, and says on its line who on the staff already
  dealt with it, or that it was resolved when what it was about went away;
  a week after that, it goes. A new member's alert goes a week after it came.
- Whoever on the staff sees the health page is alerted when it finds
  something wrong — the task queue silent, a scheduled task failed or late,
  most recent deliveries failing or some queued past every retry, the inbox
  behind, a setting to fix, a deployment check, a disk running low — once,
  and told again only if it comes back after being put right.

### Changed

- The moderation area is called Administration, and its eighteen tabs are
  gathered in four groups: To handle, Accounts, Server and Monitoring, each
  showing its own tabs. What waits in a queue is counted on its tab and on To
  handle, from every page of the area. Its addresses do not change.
- The lists of the administration can be sorted and narrowed, and the address
  keeps the choice: members by date joined, name, last sign-in or entries,
  and by role; accounts of other servers by first seen, name or server, and
  to those a member here follows; servers by accounts, name, first seen or
  last contact, and by software; reports, sign-ups and appeals oldest or
  newest first. Members now come newest first, and accounts of other servers,
  kept away or not, by when this server first saw them, newest first.
- The notifications tab that held what the moderators tell you is called
  Server, and is shown only once there is something in it.
- Removing a post of another server's account asks first, on a page that
  quotes the post and takes a note for the staff, kept in the log; once it
  is done, the account's page offers it back. The page counts the posts
  removed and leads to them, and the log's line for a removed post leads to
  the post and offers to restore it.

### Upgrading

- Restart beat: it gains an hourly sweep of the staff's alerts dealt with a
  week ago, one of those whose subject went away with nobody dealing with
  it, and a look at the health page every ten minutes. Its first look
  alerts the staff to whatever the page already marks as to fix.

## 0.2.2 — 2026-11-19

### Fixed

- An import finds a lesser-known movie that more popular titles used to hide.
- An import matches titles by year, no longer filing a remake under the original.
- An import leaves unticked two titles it matched to the same movie.
- Reviewing an import shows where each title came from beside what was found, with its poster.
- An import's notes and results are written in your language rather than in English.

### Upgrading

From 0.2.1, as `moviebuff`:

```bash
cd /home/moviebuff/moviebuff
sudo -u postgres pg_dump moviebuff | gzip > ~/moviebuff-$(date +%Y%m%d-%H%M%S).sql.gz
git fetch --tags origin
git checkout v0.2.2
venv/bin/python manage.py collectstatic --noinput
venv/bin/python manage.py compilemessages --ignore=venv
venv/bin/python manage.py check --deploy
sudo systemctl try-restart 'moviebuff*.service'
```

## 0.2.1 — 2026-11-17

### Fixed

- Importing what is ticked no longer fails when a review holds over a thousand titles.
- Catching up on new episodes of two seasons at once no longer fails.
- An import no longer puts a series you finished back on Watching.
- Importing an anime list again ticks the right episodes of a part that starts mid-season.

### Upgrading

From 0.2.0, as `moviebuff`:

```bash
cd /home/moviebuff/moviebuff
sudo -u postgres pg_dump moviebuff | gzip > ~/moviebuff-$(date +%Y%m%d-%H%M%S).sql.gz
git fetch --tags origin
git checkout v0.2.1
venv/bin/python manage.py check --deploy
sudo systemctl try-restart 'moviebuff*.service'
```

## 0.2.0 — 2026-11-16

### Added

- Movie reviews can be marked as spoilers.
- Every page credits TMDB in its footer.
- A notification can ring in a background tab, with four sounds to choose from.
- Season and episode pages show where to watch and link to more catalogues.
- A past viewing can be sent to your followers.

### Changed

- An import never files a finished series as dropped, nor grades an unfinished one.
- Mute, block and report sit in a ⋯ menu on an account's page.
- Every list of accounts looks the same and has a Follow button.
- A push notification is dropped if you are already on MovieBuff or have read it.
- On iPhone and iPad, notification settings say to add MovieBuff to the Home Screen first.
- Opening a push notification marks it read.
- Accounts without a picture show the MovieBuff or Fediverse mark, here and elsewhere.
- Import and Connections start from one tile per service, each leading to one page.
- A finished import still lists what it added and what was already there.
- The sign-up page is shorter, and usernames take up to 30 characters.
- The English interface says “movie” throughout, never “film”.
- Catch up offers only the episodes out since, each one to tick.
- A click anywhere on a post opens it.
- With request logging on, only each request's method and path are written.
- A title's history lists the latest entry first.

### Fixed

- A series' progress counts only episodes already out, and season pages offer to catch up.
- An episode taken off watched stays off when an import runs again.
- Import review pages are as wide as the rest of the site.
- Jellyfin connection errors say why and what to do, in your language.
- Tapping a push notification opens what it is about instead of a missing page.
- On a phone, an episode page shows its picture and your tracking first.
- Breadcrumbs, details panels and a person's figures fit a phone's width.
- Notified devices are listed by browser and system.
- A follower whose address holds no name is no longer named by a number.
- Your own review marked as a spoiler shows the mark others see.
- Notifications say when a like, share or answer was on your reply, and show it.
- A post whose reply shows just above it in a feed still links to that reply.
- A mention, even a private one, opens on MovieBuff instead of its author's server.
- A season or series marked watched in part says which episodes were watched.
- A Watching posted just before a viewing of the same season gives way to it.
- Grading or reviewing a finished season or series posts a rating or review, not a second finish.

### Upgrading

From 0.1.2, as `moviebuff`:

```bash
cd /home/moviebuff/moviebuff
sudo -u postgres pg_dump moviebuff | gzip > ~/moviebuff-$(date +%Y%m%d-%H%M%S).sql.gz
git fetch --tags origin
git checkout v0.2.0
sed -i '/^AP_DEBUG_BODIES=/d' .env
venv/bin/pip install -r requirements.txt
venv/bin/python manage.py migrate --noinput
venv/bin/python manage.py fetch_frontend_assets
venv/bin/python manage.py collectstatic --noinput
venv/bin/python manage.py compilemessages --ignore=venv
venv/bin/python manage.py announce_default_avatars
venv/bin/python manage.py check --deploy
sudo systemctl try-restart 'moviebuff*.service'
```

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
