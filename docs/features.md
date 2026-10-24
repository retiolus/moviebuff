# What MovieBuff does, in detail

The longer version of the [README](../README.md)'s feature list — the parts where
the behaviour is not obvious from the interface.

## The diary

A viewing is one dated entry with an optional half-star rating and a review.
Marking a film again logs it again, so **History** on a title's page is one row
per thing that happened rather than one per state: a film logged three times and
then put on the watchlist is four rows, each with the day, the grade, the review,
a link to the post it was published as, and the way to undo that one action
alone. It is a disclosure, closed until asked for, and it opens without script.

A row links to a post only when the action wrote one and kept its address —
nothing is published for a member with federation off, and an entry added before
watchlist entries federated has nothing to open rather than a dead link. Shows,
seasons and episodes carry the same history in their tracking card.

## Television

Shows, seasons and episodes are separate pages catalogued from TMDB, filled
lazily and in bounded steps: opening a show reads it and its season list in one
request, opening a season reads that season's episodes in one more, and nothing
walks a whole series inside a request.

**There is no separate TV section.** One search covers the whole catalogue
(TMDB's `/search/multi`, with an optional `type=movie` / `type=tv` filter), and a
member's Watched and Watchlist tabs hold films and shows side by side.

Marking a show or a season watched opens a picker — the log form with a checklist
above it, every released season but the specials ticked the first time, nothing
still to come ever ticked. Progress ("12 of 40 episodes") is derived from what was
logged, so a season watched through its show reads as watched with no shelf of its
own. Two rules earn their complexity:

- **A viewing speaks for what had come out on the day it was logged.** A series logged
  from a list that knew nothing about episodes ticks none of them, and reading
  that as "none seen" put a bare "0 of 4" under a Watched badge. So a viewing claims
  everything already out that day, never anything unaired, and what came out
  afterwards is the difference the catch-up nudge names.
- **A season is dated by the day it was finished, not the day it was marked.**
  Logging the episode that completes a season moves that season's viewing to its
  day and rewrites the note in place, so a peer receives an `Update` of the viewing
  it already holds rather than a second viewing. Only forwards, only a viewing the
  member already holds, and never on an import.

## Notifications

**/notifications** is what happened to an account while nobody was looking:
somebody followed it, answered one of its posts, liked or shared one, named it in
something they wrote, or accepted a follow request it sent. It makes no
distinction between an account here and one on another server — a like from the
desk next door and a like from Mastodon are the same line — because to the person
reading them they are the same event.

**Lines are piles, not events.** Everything of one kind, about one post, that
happened within twelve hours of the first of them is one line: three faces, a
sentence, and a count for the rest. The window is measured from the moment the
pile opened rather than from the last thing thrown on it, so a slow trickle of
likes cannot keep one line alive for a month and "and 47 others" goes on meaning
something. Past the window a new pile opens, and the old one keeps its place in
the past where it happened.

**It keeps up while the page sits open.** The count in the bar is refreshed by a
poll every forty-five seconds, and only while the tab is actually being looked at
— a browser with sixty tabs open must not be sixty requests a minute. A poll and
not a stream on purpose: a stream is a connection held open per reader, which on
a phone that sleeps is a connection dropped and remade all day, and a minute is
the right order of magnitude for "somebody liked your review". The same request
does both jobs on the notifications page, where it also asks whether anything has
landed under the reader; what has is **offered** rather than inserted, because a
list that grows under the eye moves everything the reader was looking at. Nothing
is pushed to a device that is not on the page — see the gap below.

**Read is one instant, not a flag on every line.** The badge counts the piles
newer than the last time the page was opened, and opening it moves the mark —
after the page has been drawn, so what was new is still shown as new that once.
Reading further back down the list does not move it: scrolling into last month is
not being told about it.

**A mention is read and not kept.** An answer to one of this server's posts is
stored, because it belongs under the post. A note that answers nothing and only
names somebody is not: it is the one thing a stranger's server can send that
concerns a member and hangs from nothing here, and storing it would make writing
somebody's name a way of writing into this server's tables. What is kept is a
line of it and the address it was written at, and the note stays whole where its
author put it. Both a `Mention` tag and addressing are required — a note that
names somebody without addressing them is talking *about* them.

**And it reaches a device with MovieBuff closed** — where the server has been
given a key pair to do it with. A browser subscribes itself once, per browser
and not per account, and the server keeps only where to reach it. Every push is
encrypted to that browser's own key before it leaves (RFC 8291), so the push
service in the middle carries something it cannot read: that is what makes it
safe to put the words of the notification in it rather than a bare "you have
mail". The text is rendered in the reader's own language by the worker that
sends it, which has no session to read one from.

**Not every kind interrupts you.** Answers, mentions and follows do by default;
likes, shares and accepted follow requests do not, and each is a switch in
Settings → Notifications. Being made to look at a phone because somebody liked a
review from 2019 is how a member comes to switch notifications off at the
operating system, where they never get switched back on.

**One push per event, on purpose** — not one per pile, unlike the page. Each
carries its own tag, so nothing collapses into anything else and a delivery
retried after a timeout replaces its own attempt rather than showing twice.

**A device is dropped the moment its push service says it is gone.** Nothing
sweeps that table and nothing expires: writing to a device is the only way
anybody ever learns it is finished, so a 404 or a 410 is acted on there and then
rather than retried. The address a browser hands over is checked against the
same guard the federation puts on a remote actor's — it is written by whoever is
signed in, and without that the send would dial whatever they typed.

**Absent by default.** A server that has never minted a key pair
(`manage.py webpush_keys`) runs exactly as it did before: the offer is never
made rather than made and broken, and the page still holds every word. Replacing
a pair already in use unsubscribes every device on the server, silently — each
has to subscribe again.

**Nothing outlives what it is about.** A like taken back, an answer withdrawn, a
post deleted, an account that its own server says is gone: each takes its lines
with it. A `Delete` arriving from a peer only clears what that same peer raised,
because a signature says who is speaking and nothing about what they may take
down.

## Outside scores and the record on a title

A title's page carries a strip of outside scores beside the members' own —
Rotten Tomatoes' critic and audience scores, IMDb, Metacritic and Trakt — from
public, account-free endpoints, so no key is configured for them. The page never
waits on them: the TMDB score already on the row shows at once and the rest are
fetched out of the render through a small HTMX request and cached, so a reader
without script still sees TMDB. A source that cannot be reached leaves its badge
off. A show is scored the same way, an episode takes the TMDB episode score, and
a season, which nothing rates on its own, shows none.

Beside it, a **details panel** holds the flat record TMDB keeps: status, release
or air dates, budget and takings, original language, countries, studios or
networks, runtime, whether a series is anime. It comes off the row the page
already loaded, so it draws on the first paint, and fills in as pages are visited.
**A fact that is not known is not drawn** — an empty row is left out, and a figure
TMDB writes as zero is treated as unknown rather than published as "$0".

## Light and dark

The site is drawn light or dark. A member picks one in **Settings → Account**,
or leaves it on *Follow my device*, which is also what a guest gets: the page
then reads the system's preference before it is drawn and switches with it.
A scheme chosen outright is written into the page and holds without scripting;
following the device needs scripting, and without it the page stays light.
Both schemes come from the same theme file — see [Theming](theming.md).

## Installable web app

Every page advertises a manifest and registers a service worker, so MovieBuff
installs from the browser and opens full screen from a phone's home screen. Three
endpoints serve it: `/manifest.webmanifest` (in the language of the request, its
shortcuts read from the same description of the navigation as the bar itself),
`/sw.js` (served with `Service-Worker-Allowed: /`) and `/offline/`.

The manifest takes `?scheme=dark` for a dark `background_color`, and each page
links the one of its own scheme. On Android 15 and later Chrome fills the strip
under an installed app's page with that colour, and reads a single one; an
installed app picks a change up the next time Chrome compares its copy with the
site's, not at once.

The worker precaches stylesheets, scripts and icons under a cache name stamped
with a digest of those files, so a deployment invalidates it by itself. Visited
pages and remote posters are kept as they are read. Never kept: `/admin/`, sign-in,
sign-out, registration, settings, password change, and the machine-readable
endpoints — stale copies of those are private, useless or actively wrong. The page
cache is emptied whenever someone signs in or out, and a new release is announced
to open tabs, which reload on demand rather than under the reader's feet.

Icons, favicons and the iOS launch images all come from one description of the
mark: `python manage.py generate_pwa_icons` (needs Pillow, in
`requirements-dev.txt`). Its output is committed, so a deployment only runs
`collectstatic`.

## Importing a history

**Settings → Import** reads a Letterboxd export (their ZIP of CSVs), a MyAnimeList
export (their XML) or a Jellyfin library (the JSON a member's own server answers
with). Adding a fourth source is one module and one line in the registry: a source
knows a file format and nothing about this catalogue; the rest of the pipeline
knows this catalogue and nothing about file formats.

**Nothing is written until the member has looked at it.** The file becomes a
proposal, one row per title, each looked up by an identifier already paired here,
then by TMDB's own number when the source carried one, then — for an anime list —
through the anime-lists correspondence table, and last by title and year. What was
found beyond doubt arrives ticked; anything less arrives unticked with its reason
and can be put right by hand.

Two things a source gets wrong are corrected on the way in. A row naming a season
is **narrowed onto that season** before anything is written, because the numbers a
source carries name the series: three episodes of season five landed on the series
would tick off the first three of season one. And **a source is not the last word
on what a title is** — Letterboxd files everything as a film, so both TMDB
catalogues are asked and a title found across the divide is offered unticked,
saying so.

The writes **complete, never replace**: a grade, a review, a date or a shelf
already set stands, so running an import on a full account is safe. Reading the
same export twice lands on the same rows, because a viewing records the reference
the far side names it by. Everything an import writes is a **record, not an
announcement** — each one is a real note the outbox serves, but none is delivered
to a follower and none appears in a timeline. A decade of viewings is not a decade
of news. Both long steps run on Celery, twenty-five titles at a time.

## Connecting a media server

**Settings → Connections** wires up the Jellyfin a member watches on, and what
they watch there is logged here as they watch it. The channel is push and
one-way: their server calls one address on this one, and this one never reads
their library or writes to it. That address carries a secret and is the whole of
the hook's authentication — the account it writes to is the one holding the
secret, never the one the payload names — so it is treated like a password, and
replacing it is the only way an address that got out is taken back.

It goes through **MovieBuff's own Jellyfin plugin**, in `jellyfin-plugin/` and
published by the site itself: an administrator adds the repository served at
`/jellyfin/manifest.json`, installs **MovieBuff** once for the whole server, and
after that every member binds their own account with a short code typed into the
plugin. Nobody has to ask an administrator for anything again, and the address
carrying the secret is handed to the plugin by the code rather than copied by
hand. Four events travel — a play watched through, a mark set or cleared by hand,
a rating, a favourite — and four switches on each side of the wire say which of
them a connection may write. Playing something to the end and ticking it by hand
are two verbs rather than one because a member may want either without the other.
A rating out of ten arrives as one out of five and **fills a gap, never replaces a
grade**. An event naming an account other than the one the connection paired with
is refused: a household shares one media server.

**Every event is written down before it is understood**, the way the federated
inbox already works: the hook stores the body, answers `202`, and a worker reads
it — because a media server holds a socket open, retries what it thinks failed,
and understanding a payload can mean asking TMDB for a title nobody here holds.
Each stored event keeps a sentence about what it was about and a sentence about
what became of it, including the ones passed over, so a member can read why
nothing happened. A replayed event lands on the row it already wrote, so the same
evening arriving three times is one viewing and a genuine rewatch next month is
not, and a binge publishes one note rather than twelve.

**An unmark on a media server is about a file on somebody's disk**, and never
reaches a viewing the member logged by hand: only rows carrying this connection's
own reference are taken back, along with the episodes such a mark swept in below
it.

Beside the live half there is a **one-shot backfill**: this server asks theirs for
their library once and files what comes back as an ordinary import, reviewed on
the ordinary import page. Nothing is dialled from the browser — pressing the
button hands the fetch to a worker and comes straight back, and a fetch that never
reports back stops being believed after a quarter of an hour. It is the only half
that calls out, and it is bounded like every other outbound call here: HTTPS only,
public addresses only, no redirects followed, an uncompressed and capped body, a
capped number of pages, a deadline over the whole fetch, and a budget on how often
one member may ask. **The key is never a task argument**, because an argument is
written to the broker and to everything that copies it: it waits on the member's
own row for the seconds between the button and a worker picking the job up, and is
wiped before the first byte leaves this server.
