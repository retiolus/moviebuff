# Changelog

## 0.6.4 — 2026-12-20

### Added

- The interface is available in Catalan.

### Changed

- Announcements show on the feed and the guest page only.
- Giving up on a season gives up on its whole series.

### Fixed

- The server stays responsive when a post is boosted widely across the Fediverse.
- Season reviews relayed from Bluesky by NeoDB's bridge are filed under their series.
- A movie given up on NeoDB shows as dropped on its post.
- Following a member from Mastodon no longer fills your home feed with their older posts.
- The post a reply answers is shown whole above it, not folded behind Read more.
- Answers to a member's reply show in the thread it belongs to.
- Deleting a reply also reaches the servers of those who liked, boosted or answered it.
- A click anywhere on a review of a movie or series opens it, as on a feed post.
- A list's preview opens the list, posters included.
- A Plex series named with its year in brackets is found when importing.
- A title's history reads the same for movies and series, and shows your whole review.
- A post grading or reviewing an episode or a season names it on the feed.
- Your name at the top of the account menu leads to your profile.
- The deployment guide says what building the Jellyfin plugin needs.
- A series marked watched but not seen to the end can be given up on.
- An episode can be removed from watched on its own page.
- Marking a series or season watched with nothing ticked asks what you watched instead of logging a viewing.
- Saving a series keeps a season watched in full whose release date moved later.
- Marking a season or series watched sends its post once to each follower and mentioned account.

### Upgrading

From 0.6.3, as `moviebuff`:

```bash
cd /home/moviebuff/moviebuff
sudo -u postgres pg_dump moviebuff | gzip > ~/moviebuff-$(date +%Y%m%d-%H%M%S).sql.gz
git fetch --tags origin
git checkout v0.6.4
venv/bin/python manage.py migrate --noinput
venv/bin/python manage.py collectstatic --noinput
venv/bin/python manage.py compilemessages --ignore=venv
venv/bin/python manage.py check --deploy
sudo systemctl try-restart 'moviebuff*.service'
```

## 0.6.3 — 2026-12-15

### Changed

- Posting a recap again updates its post, and taking its link back deletes it.

### Fixed

- The home page stays up when a link to the server is shared widely on the Fediverse.
- Profiles holding thousands of titles open faster.
- On Mastodon and other apps, a post's sentence, review and hashtags are evenly spaced.
- Relays and bridges delivering in waves are turned away far less often.
- A post's replies, likes and shares are cached like the post itself.
- A series Letterboxd lists as a movie is matched to the series of its year.

### Upgrading

From 0.6.2, as `moviebuff`:

```bash
cd /home/moviebuff/moviebuff
sudo -u postgres pg_dump moviebuff | gzip > ~/moviebuff-$(date +%Y%m%d-%H%M%S).sql.gz
git fetch --tags origin
git checkout v0.6.3
sed -i 's/^FEDI_INBOX_RATELIMIT=30$/FEDI_INBOX_RATELIMIT=600/' .env
venv/bin/python manage.py compilemessages --ignore=venv
venv/bin/python manage.py check --deploy
sudo systemctl try-restart 'moviebuff*.service'
venv/bin/python manage.py recheck_open_imports
sudo grep -rlF '"~^/notes/[0-9a-f-]+$"' /etc/nginx | xargs -r sudo sed -i 's|"~^/notes/\[0-9a-f-\]+\$"|"~^/notes/[0-9a-f-]+(?:/(?:replies\|likes\|shares))?$"|'
sudo nginx -t && sudo systemctl reload nginx
```

## 0.6.2 — 2026-12-12

### Changed

- A recap counting private entries can be posted too, saying how many the post shows.
- Titles graded alike in the year's best rated are ordered by viewings, then others' grades.

### Fixed

- Searching a long exact title with accents or commas finds it.
- A live-action movie or series that TMDB tags hentai is no longer filed as hentai.
- An imported movie no longer waits for confirmation because an obscure namesake shares its title.
- An imported movie that is a series of the same title and year arrives ticked.
- The import button counts what it imports, and the counts at the top lead to their titles.
- An imported title without a year arrives ticked when it is the only one of its exact name.
- Letterboxd imports waiting for review are looked up again with these fixes.
- Another account's shelves badge the titles you watched, are watching or want to watch.

### Security

- Django is updated to 5.2.20, with its security fixes.

### Upgrading

From 0.6.1, as `moviebuff`:

```bash
cd /home/moviebuff/moviebuff
sudo -u postgres pg_dump moviebuff | gzip > ~/moviebuff-$(date +%Y%m%d-%H%M%S).sql.gz
git fetch --tags origin
git checkout v0.6.2
venv/bin/pip install -r requirements.txt
venv/bin/python manage.py migrate --noinput
venv/bin/python manage.py compilemessages --ignore=venv
venv/bin/python manage.py check --deploy
sudo systemctl try-restart 'moviebuff*.service'
venv/bin/python manage.py recheck_open_imports
```

## 0.6.1 — 2026-12-07

### Changed

- A recap's pictures show MovieBuff's logo and the server's address.

### Fixed

- The front page no longer promises a recap within minutes, before any history is exported.
- A link to the recap before signing up shows a picture wherever it is pasted.
- A visitor who came by a friend's recap still joins as that friend's guest.
- `backfill_catalogue` says how far it is and no longer stops on titles TMDB has removed.
- A like or a dislike in Jellyfin no longer becomes a grade.
- A refused import file is logged with its reason, and its page reopened leads back to imports.

### Upgrading

From 0.6.0, as `moviebuff`:

```bash
cd /home/moviebuff/moviebuff
sudo -u postgres pg_dump moviebuff | gzip > ~/moviebuff-$(date +%Y%m%d-%H%M%S).sql.gz
git fetch --tags origin
git checkout v0.6.1
venv/bin/python manage.py compilemessages --ignore=venv
venv/bin/python manage.py check --deploy
sudo systemctl try-restart 'moviebuff*.service'
```

## 0.6.0 — 2026-12-05

### Added

- A My year tab on your profile, and a recap to share by link from 1 December to 31 January.
- New members start on a welcome page with a search and every service.
- An empty library offers the same.
- A sign-up link can name who shares it, for the newcomer to follow.
- Guests land on the best rated titles, the services and members' latest grades.
- Your days follow your own time zone, taken from your browser or chosen in Settings.
- Pornography, erotica, hentai and ecchi can be hidden, blurred or shown, by the server and each member.
- Follow or answer from MovieBuff what you find on Mastodon, through its "follow from your server".
- Visitors can follow a member from their own Mastodon or other server.
- Share or copy the link of a profile, title, person, list or post, from the installed app too.
- A year's recap comes with stories to share or download, one picture per highlight.
- The end of an import offers the year's recap once it holds enough.
- A posted recap carries the pictures you tick and shows as a recap card on MovieBuff.
- Up next lists the next episode of each series you watch and what just came out.
- Choose in Settings what your release calendar holds, and subscribe to it from a calendar app.
- A server can let visitors import their history and see their recap before signing up.

### Changed

- On a phone, the search in the top bar is a magnifier leading to the search page.
- On a phone, a title's page sets its poster beside the title, then its grades and your tracking.
- Season and episode pages are laid out like those of movies and series.
- Other servers can always find your account; the switch now only keeps it out of searches and directories.
- Other servers are told an account is suspended or erased, rather than missing.
- Incoming signatures are read as Mastodon reads them, and checked on arrival when the key is known.
- A follow request waiting for its answer fits on one line beside the account's menu.
- A big import's review shows its titles a page at a time, so it opens quickly on a phone.
- A season on your watchlist lights its series' Watchlist button, and a listed series its seasons'.
- Lists of movies or series and year recaps appear in Every server, with their replies.
- The feed of accounts you follow keeps to movies and series; a menu beside its tabs shows every topic.

### Fixed

- A series without a usual episode length on TMDB takes its latest episode's.
- A Jellyfin import dates each episode by the day it was played, not its season's last day.
- Movies brought by an import or a media server are read whole from TMDB, length and genres included.
- Undated episodes of a season still to come no longer count as out, new or tickable.
- Catch up shows only when it has episodes to list, and lists every episode it counts.
- A season still to come no longer reads as watched with its series.
- A Letterboxd import keeps every viewing in your diary, rewatches included, not just the first.

### Upgrading

From 0.5.0, as `moviebuff`:

```bash
cd /home/moviebuff/moviebuff
sudo -u postgres pg_dump moviebuff | gzip > ~/moviebuff-$(date +%Y%m%d-%H%M%S).sql.gz
git fetch --tags origin
git checkout v0.6.0
venv/bin/pip install -r requirements.txt
venv/bin/python manage.py migrate --noinput
venv/bin/python manage.py collectstatic --noinput
venv/bin/python manage.py compilemessages --ignore=venv
venv/bin/python manage.py check --deploy
sudo systemctl try-restart 'moviebuff*.service'
venv/bin/python manage.py backfill_catalogue
```

## 0.5.0 — 2026-11-30

### Added

- Links, @mentions and #hashtags in reviews and replies are links, and mentioned accounts are notified.
- An import stays open: import what is ticked in several goes, then finish it.
- An import left open shows in your account menu with how many titles are still to check.
- Importing again from a service keeps the titles you matched by hand last time.
- Someone else's watchlist shows what you both want to see, and what only one of you does.
- Swiping between tabs on a phone can be turned off in Settings.
- Import a Tautulli history.
- Import from Plex by signing in with your Plex account.
- Connect Plex to log what you watch as you watch it, with Plex Pass.
- Importing from Plex again catches titles you marked watched there.

### Changed

- The interface names servers and the Fediverse only where it helps a choice.
- Feeds and hashtag pages scroll back through their latest 800 posts.
- The admin no longer deletes movies, series or members' series entries.
- A mention or hashtag in a post from elsewhere opens its page here.
- On a phone, shelf and calendar filters fold behind one button.
- Editing a rewatch changes only its date and who can see it.
- A movie shown at a festival or a premiere can be logged.
- A movie or an episode can be logged from 60 days before it comes out.

### Fixed

- NodeInfo counts as active the members who used the site lately, and leaves out suspended accounts.
- Long addresses in posts from Mastodon no longer leave a blank before them.
- An answer from elsewhere that names you, beside the person it answers, notifies you.
- An answer naming several members here is no longer shown as edited.
- An answer from elsewhere stays deleted when a late edit of it arrives.
- Two imports started at the same moment no longer both stay open.
- Starting again an import that is still moving no longer writes its titles twice.

### Upgrading

From 0.4.1, as `moviebuff`:

```bash
cd /home/moviebuff/moviebuff
sudo -u postgres pg_dump moviebuff | gzip > ~/moviebuff-$(date +%Y%m%d-%H%M%S).sql.gz
git fetch --tags origin
git checkout v0.5.0
venv/bin/python manage.py migrate --noinput
venv/bin/python manage.py collectstatic --noinput
venv/bin/python manage.py compilemessages --ignore=venv
venv/bin/python manage.py check --deploy
sudo systemctl try-restart 'moviebuff*.service'
```

Then let the nginx site take the 34 MB a Tautulli history may weigh, as `deploy/nginx/moviebuff.conf` does:

```bash
sudo sed -i 's/client_max_body_size 10m;/client_max_body_size 34m;/' /etc/nginx/sites-available/moviebuff*
sudo nginx -t && sudo systemctl reload nginx
```

## 0.4.1 — 2026-11-27

### Fixed

- An import or a connected media server naming a movie new here no longer stops with an error.

### Upgrading

From 0.4.0, as `moviebuff`:

```bash
cd /home/moviebuff/moviebuff
sudo -u postgres pg_dump moviebuff | gzip > ~/moviebuff-$(date +%Y%m%d-%H%M%S).sql.gz
git fetch --tags origin
git checkout v0.4.1
venv/bin/python manage.py collectstatic --noinput
venv/bin/python manage.py compilemessages --ignore=venv
venv/bin/python manage.py check --deploy
sudo systemctl try-restart 'moviebuff*.service'
```

## 0.4.0 — 2026-11-26

### Added

- Import your history from a Trakt export, lists included.
- A Letterboxd import brings your lists along, in their order and with your notes.
- Reviews and replies say which language they are written in, here and to other servers.
- Each title of an import links to its page on Letterboxd or MyAnimeList.
- Titles matched or offered in an import open their page here in a new tab.
- The interface is available in Basque.
- Each interface language is named in itself in the language menus.
- A server running its own changes can link every page to its own source code.

### Changed

- Watching a title takes it off your watchlist, unless you turn this off in Settings.
- Requests to other servers name the MovieBuff version and the server they come from.
- MovieBuff is licensed under the GNU AGPL v3 or later; the Jellyfin plugin stays under the GPL v3.
- The French interface uses one word per idea, the words Mastodon and NeoDB use.
- An import's Find it page also has Back to the list and Leave this one out above the results.
- A server gets a member's recent posts once, however many of its accounts follow them.
- A follow asked again by its server is answered without resending posts or notifying.

### Fixed

- Deleting a post takes it down on BookWyrm servers too.
- A delivery from a briefly unreachable server is kept and read once it answers.
- Posts and accounts deleted elsewhere go from here too.
- An account's address answers in any case, as its WebFinger name already did.
- An account's address pasted into the search opens its profile.
- Search and imports find titles TMDB hides by default.
- The Activity tab orders filled-in past and imports by when they happened.
- Watching a title again keeps an earlier viewing whose date is unknown.
- An import skips values of the wrong kind or out of range in the file.
- An import refuses a damaged or password-protected file with a message.
- A Letterboxd or Trakt export too large or locked is refused saying why.
- Your follow of an account survives its server answering one of your replies or likes.
- An account that unfollows you leaves your followers whichever way its server says so.
- A delivery that is not a JSON object is refused on arrival.
- An answer, boost or deletion that fails to save reaches no other server.
- With federation off for the whole server, deleting a post tells no other server.
- A send to a server that cannot answer for now is retried, and stopped when it never will.
- Other servers paging through an outbox or follower list see each item exactly once.

### Upgrading

From 0.3.0, as `moviebuff`:

```bash
cd /home/moviebuff/moviebuff
sudo -u postgres pg_dump moviebuff | gzip > ~/moviebuff-$(date +%Y%m%d-%H%M%S).sql.gz
git fetch --tags origin
git checkout v0.4.0
sed -i '/^ACTIVITYPUB_USER_AGENT=/d' .env
venv/bin/python manage.py migrate --noinput
venv/bin/python manage.py collectstatic --noinput
venv/bin/python manage.py compilemessages --ignore=venv
venv/bin/python manage.py check --deploy
sudo systemctl try-restart 'moviebuff*.service'
```

## 0.3.0 — 2026-11-22

### Added

- The staff is alerted to reports, sign-ups, appeals and held mentions.
- The staff is alerted when the health page finds a problem.
- Server managers are told when a new MovieBuff is released.
- A watched title's menu offers Watched again today, and Watched again… for another day.

### Changed

- The moderation area is now Administration, its tabs in four groups.
- Administration lists can be sorted and filtered.
- The moderators' notifications tab is now Server, shown only when used.
- Removing a remote post asks first and can be undone.
- Moderators remove a review alone or a whole post; the entry stays in your library.
- A title's page puts its grades and details under the poster, and on a phone reads top to bottom.
- A title has one rating and one review, kept on your first viewing of it.
- A movie not out yet can no longer be marked watched or rated.
- A series you dropped stays dropped until you log an episode watched after dropping it.
- A review is sent to your followers whenever you write or rewrite it, even on an old viewing.
- The hour to take something back in one press counts from its post, not from a later edit.
- A viewing can no longer be dated in the future; one logged for today keeps its time.
- Saving a log without changing anything says so and posts nothing.
- Taking an entry back follows one rule for movies and series, wherever it is done.
- Taking back an entry that never had a post deletes it.
- Removing a season or a series takes every episode ticked under it and your standing.
- The page asking what becomes of an old post is shorter.
- Settings › Federation no longer has switches per kind of entry: each entry's visibility decides.
- When two pages of one movie are merged, your posts about it name the page kept.
- A review can be 2,000 characters long, for a movie as for a series.
- Reviews from other servers are kept up to 10,000 characters.
- A long review or post folds behind Read more in feeds and review lists, never on its own page.
- Imports and Jellyfin hold back titles not out yet, future dates and viewings you took off.
- An import moves a series' standing by the site's rules, and keeps today's time.
- An import never sends anything to your followers, even when it completes a post.
- A Jellyfin play older than 30 days is published without being sent to your followers.
- Jellyfin asks before logging a rewatch, or a rating with nothing watched.
- Jellyfin logs a play at the time it happened, and a season marked played as one post.
- A Jellyfin title you sort goes out to your usual audience, no longer unlisted.
- In the installed app, a page on its way shows a bar at the top.
- Touching a link again while its page loads no longer starts the load over.
- Pages load faster: browsers keep stylesheets and scripts until they change.
- A widely shared post no longer slows the server: what is public is cached for a minute.

### Fixed

- Taking a title back tells your followers once, and never about something never posted.
- Taking back an episode of an evening an hour later rewrites the evening's post.
- Catching up on episodes of another day no longer rewrites tonight's evening.
- A Dropped post now stays when you watch on; a Watching from minutes ago goes when you drop.
- A movie put back on your watchlist minutes after taking it off is posted again.
- A second viewing of a title is posted as "Rewatched".
- Rating an episode of an evening keeps it in the evening and posts the rating apart.
- An episode of an evening moved to another day leaves the evening with a post of its own.
- Changing who sees a posted entry warns that its old replies and reactions are gone.
- A series viewing already taken back no longer offers Edit and Delete that led nowhere.
- An episode logged today from its own form joins the evening, like a tick.
- Importing a movie you had taken back no longer fails with an error.
- An imported series records which service it came from.
- Imported Letterboxd reviews no longer show their HTML; links to other sites keep their address.
- Imports keep reviews whole, up to 10,000 characters.
- Reviews an earlier import cut short come back whole.
- Series posters sent to other servers carry a description for screen readers.
- Other servers find an account however they write the case of its name.
- Posts from other servers are accepted up to 1 MB, as on Mastodon.
- A delivery another server refuses for good is no longer sent again.
- Web apps can look an account up from the browser, as WebFinger requires.
- Servers that look for WebFinger through host-meta now find it.
- Mastodon shows how many likes and boosts a post has, and can find its replies.
- A NeoDB post that quotes its comment no longer shows it twice.

### Upgrading

From 0.2.2, as `moviebuff`:

```bash
cd /home/moviebuff/moviebuff
sudo -u postgres pg_dump moviebuff | gzip > ~/moviebuff-$(date +%Y%m%d-%H%M%S).sql.gz
git fetch --tags origin
git checkout v0.3.0
venv/bin/python manage.py migrate --noinput
venv/bin/python manage.py collectstatic --noinput
venv/bin/python manage.py compilemessages --ignore=venv
venv/bin/python manage.py restore_cut_reviews
venv/bin/python manage.py check --deploy
sudo systemctl try-restart 'moviebuff*.service'
```

Then add the ActivityPub cache of `deploy/nginx/moviebuff.conf` to the site, and reload nginx:

```bash
sudo install -d /var/cache/nginx
sudoedit /etc/nginx/sites-available/moviebuff.conf
sudo nginx -t && sudo systemctl reload nginx
```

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
