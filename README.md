# MovieBuff

A federated film and television diary. Log what you watch, rate it, review it,
keep a watchlist — and follow the people whose taste you trust, wherever their
account happens to live.

MovieBuff speaks [ActivityPub](https://www.w3.org/TR/activitypub/): an account
here can be followed from Mastodon, and the viewings, grades, reviews and
watchlist entries it publishes are written in a vocabulary catalogue servers
such as [NeoDB](https://neodb.social) already read. A viewing logged here is an
ordinary post — it travels, and it stays yours.

> **In continuous development.** MovieBuff is written in the open, one feature at
> a time, against a live instance. There is no release, no version number and no
> stability promise: the schema moves, the wire format gains fields, and pages
> get reshaped when something turns out to read badly. Run it if that sounds like
> your kind of thing.

## What it does

- **A diary, not a database.** A viewing is a dated entry with an optional
  half-star rating and a review. Watch something again and it is logged again —
  a title keeps its history instead of being overwritten by its latest state.
- **Films and series in one place.** Shows, seasons and episodes are catalogued
  from TMDB the way films are, and progress is derived from what you ticked off.
  There is no separate TV section: one search, one profile, one set of shelves.
- **Series without spoilers.** What people say about an episode past the one
  you reached — on a series you are watching or mean to watch — is folded under a
  line saying where you are, with the episode's name and the replies under it.
  One click opens it; a switch in Settings turns the guard off. An author can
  mark their own review as a spoiler, and it travels as a content warning.
- **One search box for everything.** It suggests titles as you type. A title
  is looked up on TMDB in the reader's language — films and series asked apart
  and merged — read as far as they scroll and kept ten minutes for the next
  person asking; "dune 2021" narrows to that year, the title the words
  name goes first, and each result says whether the reader has already watched
  it or means to. The people the words name — an actor, a director — come first,
  with a filter of their own beside films and series. `@name` looks for
  accounts, `#word` opens what is filed under that word, a pasted link opens
  what it points at, and an account typed by name — here, or elsewhere and
  already known here — is offered above the titles.
- **An evening says which episodes.** Ticking episodes off one at a time is one
  post for the sitting, and that post says what the sitting was — "watched
  S01E10–E11, S01E15–E19", not a season that happens to be under way. Season and
  episode, never bare numbers: the line carrying them names the series and
  nothing else, so it is the only place the season can be said. Two evenings on
  the same season read as two different evenings, here, on another server, and
  in the sentence the post publishes to servers that log nothing.
- **A card names three things and each one leads somewhere.** The title is the
  series and opens the series; the chip beside it says which season or which
  episode and opens that; the badge says how the series is going, because the
  title is what it sits next to — an episode of a show still running is not a
  show somebody finished. The shelf that viewing files the series on says the same
  thing: an evening spent on a run still going puts it among what somebody is
  watching, on their page here exactly as on their page at home.
- **Who made it.** A film, a series, a season and an episode each say who
  directed or created them, under their title, then who is in them — the head of
  the cast in one row of portraits that slides sideways — and who wrote, scored,
  shot and cut them; everyone else, by department, is on the title's full credits
  at `/people/credits/<kind>/<id>/`. A series counts how many episodes each of
  them was in. TMDB answers it in the call the page already makes, so it costs
  nothing more. Every name opens the person's page at `/people/<id>/`, numbered
  here rather than by TMDB (somebody found by a search gets one the first time
  they are opened, through `/people/tmdb/<id>/`): who they are, and everything
  they worked on, by trade — acting, directing, writing… and appearances as
  themselves apart — drawn as a shelf is and read with a shelf's own controls:
  films or series, decade, genre, and ordered by how well known each title is,
  its release, its name, its TMDB grade, or the reader's own grade and last
  viewing. What the reader has watched or is watching is marked on it and counted.
- **A calendar of what is coming.** A tab on your own library, and the one
  reading of your shelves rather than another shelf: the episodes of the series
  you are in the middle of and the films you are waiting for, as an agenda of
  days or as a month. A film carries one line per kind of release — in cinemas,
  streaming, on disc — because "when can I watch it at home" stops being
  answered by a film that has already left cinemas. The glyph says which of
  those it is, and so whether it is a film or an episode; the colour says which
  shelf it is on. Two checkboxes widen it to your whole watchlist and to what
  you have already watched, and it can be kept to films or to series.
- **Dates for where you are.** A film opens in one country months before
  another. Pick a country in Settings and the calendar counts from that one,
  naming the service that carries it there; a date this server holds for nowhere
  in particular says so rather than flying under your flag. Those dates are the
  one thing here nothing else ever refetches, so a nightly pass on `celery beat`
  keeps them true — see `docs/deployment.md` §8.
- **Lists of films and series.** A list holds whole films and whole series —
  never a season or an episode — in the order its editors choose, each with an
  optional note saying why it is there, and is read with the controls a shelf
  is — to films or to series, by decade and genre, by name, release date, length, the TMDB grade, and
  the reader's own grade and last viewing. Who may see it is one of the Fediverse's
  four degrees: public, unlisted (anyone with the link or on its owner's page, and
  their followers in their feed; kept off This server and Every server, and its
  page and its owner's Lists and Activity tabs out of search engines, here and on
  another MovieBuff server; a reply to it names it to signed-in members only), followers
  only, or private. Its owner shares it with other accounts on this server, each of whom
  can view it whatever its visibility or also edit it — its titles, their order,
  the notes, its name and description. Who reads it, who is on it and whether it
  exists stay the owner's. A list is published to the Fediverse as a post, by its
  visibility: its name, what it is for and a link, carrying the list in NeoDB's
  own shape (a `Shelf` of `ShelfItem`s), so a NeoDB server keeps a copy that
  follows its edits. Changes go out about a minute after the last one. Adding,
  taking off, moving or annotating a title never reads as an edit, on Mastodon or
  on NeoDB; a rename or a new description does. A private list stays on this
  server. Lists made
  before lists federated are written without being announced, and leave at their
  next change. An unlisted list is public on a NeoDB server, on the page of each
  title it holds too. Lists of accounts elsewhere are read on their page here,
  under Lists, with the same controls; one whose post carries a content warning is
  folded behind it there, titles and notes with it, and its name kept out of its
  page's title. That includes
  NeoDB collections, of which
  only films and whole series come across; the rest is counted. A list from an
  account nobody here follows is checked with its server at most once a day while
  it is shown, and goes once its author has taken it down.
- **Follow anyone, anywhere.** Follows, likes, boosts and replies cross server
  boundaries. Reviews from accounts you follow appear on the local page of the
  film they are about, beside the ones written here.
- **A grade, read three ways.** The ratings card says what members here gave a
  title, what accounts on other servers gave it, and where it lands once both
  are counted — three figures on one line, each under the number of people
  behind it. The last one weighs the other two by that count rather than
  averaging two averages, so one grader on a quiet server cannot outweigh a room
  full of members here.
- **What the people you follow made of it.** Beside those figures, a card
  naming everyone you follow who has touched this title: where it stands for
  them, the grade they gave, and on a series how far in they have got. Their
  reviews lead the lists below, and each such row says why it is at the top.
  Mutual follows come first — the closest thing here to a friend. How far
  somebody is into a series is the furthest episode they marked and never a
  fraction: only this server's own members have every tick recorded here, and
  an outbox is not a register.
- **Reviews arrive a screenful at a time.** A title's page shows the first of
  what members wrote and the first of what other servers said; the whole of
  either is a page of its own, which is also an address worth sending.
- **One feed, three ways to read it.** The accounts you follow, everyone
  posting on this server, or every server this one has heard from — that last
  one holding what reached us from anywhere, followed or not, as long as it is
  about a film or a series: a post naming one, or an answer somewhere down a
  conversation that started from one. What else a followed account says stays
  in the feed of whoever follows it. Your own posts are in it; the feed of
  accounts you follow leaves them out until you ask.
- **An answer says what it is answering.** A reply in a feed carries a line
  above it naming whoever was answered and the film or series the conversation
  was about, and opening the post itself. When the post is on a server this one
  has never held anything from, it is fetched — out of band — so the line has
  something to say, and so is the one above it, up to five posts up the
  conversation, until one of them is about a film or a series. The answer is read under that post as well, so a
  conversation this server holds both halves of is not shown as two strangers
  talking past each other.
- **A peer's account is read here, not there.** Their page, their posts, their
  answers and the way into any of them are addresses on this server — including
  for an account it has never held, which it goes and finds when the page is
  opened. The original stays one click away in the menu on every card, and the
  moment at the end of a byline opens the post it dates.
- **The conversation is fetched, not waited for.** A post that arrived here
  arrived without its thread: the answers were written to an audience that did
  not include this server. Opening a post asks for the rest of the conversation
  and walks the `replies` collections under it — out of band, once every fifteen
  minutes per post, and under caps on depth, pages, four minutes of a worker and
  how much one page view may bring in, each read from a budget of the server it
  asks. The page does not wait for it: it says the conversation is being
  fetched and puts the answers in as they arrive, holding off while you write. A post of your own is walked too: its own answers were addressed
  here, but what somebody said back to one of those was not. Every answer is
  fetched from the server that published it rather than believed from the
  collection that named it.
- **An answer is a post, and is drawn like one.** Wherever a reply is read — the
  last two under a card in a feed, or the whole thread on the post's own page —
  it is the same thing: a face, a name and the handle that says which server it
  is on, and under it the same four controls a post carries, one size down.
  Like it, answer it, boost it, or open the menu for its address, the original,
  and — for your own — taking it back. The box an answer is written in is folded
  until the reply control is pressed, opens under the post or under the answer
  being answered, and works without a line of JavaScript. A thread indents twice
  and then comes back to the margin, where each answer names who it answers, and
  is read fifty at a time.
- **Shelves worth browsing.** Watched and watchlist, ordered and filtered by
  decade or genre, and kept to films or to series when they hold both — the same
  grid for your own account, someone else's, and one on another server.
- **Notifications that say what they are about.** Follows, likes, shares,
  replies and mentions — wherever they came from — on a page of their own, each
  carrying the poster and the title of the post it concerns, the words of an
  answer, names that open the profile behind them, and a follow-back button on
  a line about one new follower. A rule marks where the last reading stopped.
  Everything of one kind about one post is a single line. Thirty people liking
  a review is one line,
  not thirty. The count keeps up while a page is open, and — where the server
  has been given a key for it — a notification reaches a device with MovieBuff
  closed, encrypted to that browser and to nothing else.
  What the moderators tell a member (a decision about their account, how a
  report they sent ended, an appeal's answer, a finished data export) lands on
  the same page under its own tab, with no one named, and has a push switch of
  its own.
- **Bring your history with you.** Letterboxd, MyAnimeList and Jellyfin exports
  are read into a proposal you review before anything is written, and an import
  fills gaps rather than overwriting what you already logged. A title matched
  only on another server's word is offered unticked.
- **Wire up your media server.** A Jellyfin plugin of our own — it lives in
  `jellyfin-plugin/` and is served by the site — reports what you watch there as
  you watch it. One install for the server, then each member binds their own
  account with a short code. Afterwards, film, series, season and episode pages
  offer that member — and nobody else — a link that opens the title on their own
  server; the looking-up happens there, in their own session, so this server is
  never told what their library holds. A title nothing here can place waits at
  `/connections/to-sort/` for the member to say what it is: a notification says
  so once when that list opens (pushed unless switched off), and a dot on the
  account menu and a count on Settings › Connections stay while anything waits.
- **Scores from elsewhere.** Rotten Tomatoes, IMDb, Metacritic, Trakt and TMDB
  sit beside the members' own average, fetched from account-free endpoints, out
  of the page render.
- **Installs like an app.** A web app manifest and a service worker, so it opens
  full screen from a phone's home screen and says something useful offline.
  On a phone, a sideways swipe moves between the tabs at the top of a page,
  and touching the lit entry of the bottom bar scrolls back to the top. Pages
  and tabs slide or fade on a touch screen only; with a mouse they open at once.
- **English and French**, chosen per account.
- **Sign-ups the server chooses.** The staff set the mode under `/moderation/`
  › Settings: `open`, `approval` (an applicant says why they want to join — the
  staff may require it — and the account is made only when a moderator accepts
  it under `/moderation/` › Sign-ups) or `closed`, with a message of their own on
  the sign-up page. Until they do, `REGISTRATION_MODE` from the environment
  decides, `approval` by default; nothing switches it on its own. NodeInfo's
  `openRegistrations` follows the mode. On a server that sends e-mail, the
  applicant first confirms their address through a link that works for a day,
  sent again on demand; one address is sent three links an hour and ten a day
  at most, however many sign-ups name it. A request whose link ran out no longer
  holds its name and is deleted within the hour. A request that needed no
  moderator still needs none at confirmation only if its invitation stands, or
  sign-ups are still open, and its provider was not blocked meanwhile; otherwise
  it waits for a moderator. Without e-mail, nothing is asked and nothing is held
  up. A moderator accepts or turns down each request, or many at once, with a
  reason for whoever is turned down: the applicant is written to, and told again
  at the sign-in page for thirty days by giving their password, during which the
  name stays held. A moderator may also delete a request in any state, writing
  to nobody. A request nobody answers is dropped after thirty days, its name
  free again. Signing up shows the rules and asks to agree
  to them and to the terms, keeping when it was done; names that would pass for
  the server or its staff (`admin`, `support`…) are refused, and so are
  addresses from an e-mail provider the moderators blocked, with the domains
  under it. One address sends five sign-ups an hour at most (see
  `TRUSTED_PROXIES` in [docs/deployment.md](docs/deployment.md), or every
  visitor is one address).
- **Invitations.** Whoever holds a role with "Invite people" makes links at
  `/moderation/invites/` that last from half an hour to forever and make from
  one account to any number, at `/invite/<code>/`. An invitation makes the
  account without a moderator, whatever the mode, closed included, and the
  account keeps who invited it. Whoever answers sign-ups sees every invitation
  and may withdraw any; an inviter withdraws their own. An inviter's open
  invitations are withdrawn when a change of role takes the right to invite from
  them, and deleted with their account.
- **A moderation area with roles.** `/moderation/` opens for the staff only —
  anyone else is answered `404` there — on what is waiting (open reports,
  sign-up requests to answer), the moderation log and the roles. Roles are Mastodon's:
  named, ranked, each granting permissions; whoever manages them changes only
  the roles ranked below their own, and hands out only what they hold.
  Superusers stand above every role. The log keeps who did what to whom for
  three years, then only what was done and when.
  A Figures tab sets what happened in the last 7, 30 or 90 days (new members,
  entries, posts, reactions, reports, decisions, servers met) beside the
  period before it, and a Health tab, for the staff who may see it, shows the
  queues, when each task on a clock last ran, failing deliveries, backlogs,
  pending migrations, configuration, disk and versions. A Held tab lists the
  strangers' mentions the spam filter kept back, one line a note, to release,
  reject, or reject and suspend the sender; its thresholds and listed words are
  under Settings. A Hashtags tab hides a hashtag's page here or shows it again,
  and lists the hashtags in use lately.
- **What the server says about itself**, written by its staff from
  `/moderation/` and read by anyone under `/about/`: a description, contact
  addresses, the rules (numbered, retired rather than deleted), how moderation
  works, terms of service, a privacy policy that can start from MovieBuff's
  draft, and a legal notice naming the publisher and the host. Each is written
  once, in the server's own language: the pages around them are translated,
  what the staff writes is not. A part left empty is left out, never shown blank; a whole section with
  nothing in it says so, and the staff's home lists what is still to set up. The
  staff can also run announcements, shown at the top of every page until they
  end or the reader closes them.
- **Two-step sign-in**, for any member who wants it (Settings › Security): an
  authenticator app scans a QR code, and ten single-use backup codes are shown
  once. Signing in then asks for a code after the password, the admin's own
  sign-in included; so do changing the password, making new backup codes and
  turning it off. Turning it on signs the account out everywhere else, and a
  lost phone is undone with `manage.py disable_two_factor`. Django admin keeps
  a staff member off their own password, name, standing and deletion, which a
  borrowed session would use to shut the owner out.
- **Deleting one's account** (Settings › Security › Delete my account), with the
  password, and a code when two-step sign-in is on. The account is hidden at once
  exactly as a suspended one is, here and on other servers, and erased thirty days
  later by the same hourly sweep, which sends its farewell `Delete`. Until then the
  member, signing in, reaches only the page that calls it off, their standing, the
  copy of their data and their security settings; calling it off puts the account
  back and sends the whole actor document again. Only the member can call it off:
  a moderator's lift does not, though whoever may erase accounts can erase it at
  once. A member the moderators limit, freeze or suspend cannot delete their
  account from here while that holds.
- **Export my data** (Settings › Account), one archive a day, open to every
  member, one who is leaving or whom the moderators froze or suspended included
  (a suspended member reaches it from their standing page). A worker builds one zip and the
  member is told in their notifications: readable JSON of what is theirs (account,
  films, series, lists, follows, blocks, likes, replies, decisions about them and
  their appeals), their outbox as other servers read it, Letterboxd CSV files for their
  films, and a README. It is kept seven days under `EXPORT_DIR`, outside anything
  served, fetched only by its owner, and deleted with the account. Never in it: the
  password, sessions, two-step codes, private key, push subscriptions, a media server's
  secrets, addresses, moderators' notes.
- **Light or dark**, chosen per account or following the device, and every
  colour, corner and shadow read from one theme file another look can replace
  — see [docs/theming.md](docs/theming.md).

## Federation

WebFinger, actor documents, a signed inbox and outbox, followers and following
collections, and delivery through a worker with retries. The verbs travel both
ways: `Create` / `Update` / `Delete`, `Follow` / `Accept` / `Reject` / `Undo`,
`Like`, `Announce`, `Block`, and replies. An account that is erased says so once
to every server following it, that it wrote to directly — an answer, a
reaction, a follow, a block — or whose accounts liked, boosted or answered one
of its posts, signed before it goes, since the key goes with it. Every fetch this server makes is signed, by its own actor at `/actor`
(`acct:<domain>@<domain>`, whose `/actor/outbox` is always empty) unless it is
made for one member, but for WebFinger, NodeInfo and a public list's titles,
which are asked unsigned; a GET signed by an account a post is for reads it,
checked against a key already held, never fetched while the request waits. One that
verifiably comes from an account kept apart from a member — a block either way —
or from a suspended server reads nothing of theirs: not their posts, their
outbox, their shelves, their lists or their follow lists.

Every entry — a viewing, its grade and review, a place on the watchlist, films
and series alike — and every answer has one of four visibilities, Mastodon's own:
public, unlisted, followers only, and direct (for an entry, which names nobody:
only me). It is chosen in the form that writes it, and an entry made in one tap,
imported or reported by a media server takes the account's default, set in
Settings › Privacy. The note it publishes is addressed and delivered that way;
the profile, the shelves, a title's reviews and the accounts-you-follow block
show it only to whoever may read it; a title's average counts only public and
unlisted grades; and a note for fewer than everyone is served only to them —
never to an unsigned request. Changing an entry's visibility withdraws its note and
publishes a new one. An answer reaches no wider than what it answers.

A member can approve their followers (`manuallyApprovesFollowers`): a Follow
from anywhere, this server included, then waits in their notifications and on
a Requests tab beside their followers until they accept or refuse it, and
followers already there stay. A follower can be removed, which sends their
server a `Reject`. Following an account elsewhere that approves its own reads
as a request to follow.

A member can block an account, here or anywhere, from its page, after a page
that says what it does. Every follow between the two ends (an `Undo` of ours, a
`Reject` of theirs), their server is sent a `Block` (`/blocks/<uuid>` under the
member's actor, lifted by an `Undo` that embeds it), and neither can follow,
answer, like or boost the other. A mute sends nothing and cuts nothing. Either
way, and for an account that blocked the member, what that account posts,
boosts and answers stays out of the member's feeds, threads and a title's
reviews, and it raises no notification; a block also clears what it had
raised. Across a block, either way, each side signed in sees on the other's page
only that a block stands — no entries, shelves or lists. What the blocked
account answered under its blocker's words is read by nobody, and the places
either gave the other on a list do not hold while the block lasts. Both lists are in Settings › Blocked and muted, with
the button that takes each back.

A member can report an account, or one of its posts, from its page or the post's
menu: what is wrong with it (spam, illegal content, a broken rule of this server
with the rules it breaks, something else), which of the account's latest posts
show it, and a few words. Anybody, signed in or not, can also send a notice from
`/about/report/` — the addresses of what they report, why, their name and e-mail
address unless it shows the sexual abuse of a child, and a statement of good
faith, as the Digital Services Act asks (art. 16). They land at a private page
that says it was received and, once decided, what was decided and how to
contest it; with `EMAIL_HOST` set they are e-mailed both too.

Every report keeps a copy of the account and of the posts it names as they read
when it was made, whatever they were written for, so a post withdrawn, pruned or
kept to followers since is still read by the moderators. Reports are answered at
`/moderation/reports/` by whoever handles them: a queue, open ones oldest first,
narrowed by origin, category, server or account, closed several at once; on a
report, its category and rules can change while it is open, notes are kept for
the other moderators, and closing it asks how it ended — action taken or no
violation — and may close every other open report on the account. Each step is
in the moderation log. The copies go six months after a report is closed, who
sent it and whom it was about three years after.

For an account elsewhere, a checkbox on the member's form, or a moderator once
later, sends the report on to that server as a `Flag` — signed by `/actor`,
naming the account then the posts, never the member, nor the category or the
rules, which no Flag carries. What the member wrote goes with it only when they
ticked the box themselves; sent on by a moderator, it stays here. Whether that
server took it is written on the report; one it never took may be sent again. A
`Flag` another server sends about one of our accounts or posts, to an account's
inbox or the shared one, lands in the same queue — and so does one about an
answer written to one of ours from elsewhere, which Mastodon passes on to the
server it answered.

A moderator can keep a whole server away, its subdomains with it, from
`/moderation/servers/`. Suspended, its deliveries are refused with a `403` before
anything is kept, nothing is fetched from it or sent to it, the follows across
are cut, and what it sent is shown nowhere; a purge then forgets its accounts,
their posts, reviews and lists, empties their answers, and keeps the reports and
what our members decided about them. Limited, it is off the feed of every server
and the tag pages, its posts reach a member's feed, answers and title pages only
if they follow the account, a follow from it waits for the member to accept it,
and its profile, post and list pages open with a banner saying so. A block may
also refuse the server's reports, alone or beside either, carry a public comment,
and have its name half hidden: the About page lists every suspended or limited
server with its comment, NodeInfo nothing. One account of a server otherwise
dealt with may be suspended or limited the same way, alone; and one post or
answer may be removed: out of sight for everybody here, whatever arrives of it
later, an answer keeping its place in its thread said to be removed, and nothing
sent to its server.

Members of this server are moderated from the same Accounts tab (the "This server"
switch), by whoever may warn, limit, freeze and suspend accounts. Every sanction is
a decision the member is told: a warning, a limit or a freeze (either may end on a
day the moderator picks), a suspension (the account is erased thirty days later, or
at once by whoever may erase accounts), lifting one of them, and removing one entry,
which goes through its own app as if the member had deleted it for good, so its post
is withdrawn on other servers. A decision carries an optional reason and the rules it
cites as they read then, is kept on the member's record and in the log, and is
e-mailed to them when the server sends mail. The member reads their restriction and
their decisions at `/accounts/standing/` (the one page a suspended member can open),
and a banner on every page points to it until they have read it. A report about a
member offers the same decisions from its page, with the report's rules ticked,
and removing the posts it names; the report is closed by the moderator, never by
the decision. Nobody acts on themselves, a superuser or someone of their own rank
or above.

A member may appeal a decision once, within thirty days of it: a warning, a limit, a
freeze, a suspension or a removal (not a lift), from the decision on
`/accounts/standing/`, which a suspended member can do too. The appeals wait in the
Appeals tab of `/moderation/` (own capability, counted on the Waiting page) for a
moderator other than the one who decided, who may act on the member. Accepting
marks the decision overturned and, if the restriction it set is still on the
account, lifts it (a removed entry is not put back: the member may post it again);
turning down keeps the decision. The member is told the answer by notification and
by e-mail, the log keeps who answered, and the appeal is kept and erased with its
decision.

A limited member is kept here as a limited account of another server is: off the
feeds and tag pages of whoever does not follow them, out of the rating figures, a
follow from them waiting for the member to accept it; and what they write for
everyone goes out unlisted, while their entries keep the visibility they chose. A
suspended member is read by nobody here (feeds, reviews, ratings, answers, search,
notifications, profile, lists, follow lists and counts, the accounts-you-follow block); their outbox, collections, shelves, notes and lists answer
404, and their actor document is cut to what identifies the account and its key,
with `"suspended": true` (`toot:suspended`, as Mastodon serves it). Suspending and
lifting each send their followers an `Update` of that document; nothing else of
theirs leaves but withdrawals and the `Reject` of a new Follow, and nothing sent
to them is taken in but what settles a follow or takes something back. Their
follows stand through the thirty days, and the account's farewell `Delete` still
goes when it is erased. A frozen member changes nothing on the network side.

Every server this one has met has a record there: when it was first and last
heard from, what its NodeInfo says it runs, how much is held of it, the
moderators' notes, and how deliveries to it fare. Deliveries stop once it has
failed on seven distinct days, as Mastodon's do, and start again on their own as
soon as one goes through or it sends something that checks out; a moderator may
also stop and restart them by hand. A failure is no answer, a `5xx`, `401`,
`408` or `429`: any other refusal says the server is there.

An entry's note ends on hashtags (`#Movie`, `#TV`, `#Watched`, `#Rated`), declared
in its `tag` array and linked to `/tags/<word>` here. That page lists what is
filed under the word: this server's public posts, and what other servers sent
under it about a film or a series.
A hashtag the moderators hid keeps its page, which lists nothing and says the
hashtag is not listed on this server.

A post or answer from an account nobody here follows, naming or answering
members here, is screened before anything of it is kept or told: it is held when
it names at least three members of this server, contains a word the moderators
listed, or carries a link and comes from an account this server first met within
the last day (the thresholds, the words and the switch are the moderators').
Held, it is stored nowhere and raises no notification until a moderator either
releases it — it is then taken in as if it had never been held — or rejects it. An edit
waits with its note, a `Delete` from its author drops it, and held and rejected
deliveries are forgotten after fourteen days, or as long as the moderators set.

The feed of this server and the feed of every server are open to guests. A
peer's post is on a public feed only when its author put it there — the public
collection in `to`. An unlisted one (public in `cc` only) is read by anyone
holding its address, under the title it is about and in the thread it belongs
to, but on no feed of strangers and no tag page, and its page asks search
engines not to index it, as does its author's page here while it draws it.

Outside the feeds too, what a peer wrote is shown to whoever it was written
for: a post, an answer, a viewing or a review written for its author's followers
is read by a member who follows them (or whom it names), never by a guest, and
never counted in a title's average; a direct one only by the accounts it names,
and never in a title's block of accounts you follow. Nothing narrower than
public is boosted from here — a boost made before a post narrowed can still be
taken back — and a peer's boost of ours made for its followers is not listed in
the note's `shares`. A post that reaches a member's own inbox naming
nobody — sent blind, `bto`/`bcc` stripped as the sender must — is direct to
that member.

Titles, summaries, seasons and episodes are shown in the reader's language
when TMDB translates them; what a note carries to other servers does not
change with who reads the page.

Two servers agree on what a film *is* through the identifiers an entry carries and
the catalogue addresses a title has already been paired with — never by reading
an id out of a foreign URL. Interoperability is treated as part of the product:
a change that breaks it is a broken change, even when the local interface is
fine.

The wire format, the verbs and the identity rules are in
[docs/federation.md](docs/federation.md).

## Built with

Django 5.2 on Python 3.11 or later, server-rendered templates with a little HTMX,
PostgreSQL, and a Celery worker on Redis for everything that leaves the machine.
TMDB is the only catalogue source. Every page is sent a Content-Security-Policy
keyed to a nonce of its own, so a script the server did not write into the page
does not run ([docs/deployment.md](docs/deployment.md), §4).

## Documentation

- [Running a server](docs/deployment.md) — what is specific to MovieBuff:
  configuration, the worker and its timer, updating a live instance
- [Federation](docs/federation.md) — the wire format, the verbs, how two servers
  agree on which film they mean
- [What it does, in detail](docs/features.md)
- [Translations](docs/translations.md)
- [Theming](docs/theming.md) — the design tokens a theme defines and the
  stylesheets read

## Contributing

Development happens on [Codeberg](https://codeberg.org/retiolus/moviebuff) —
issues and patches there. The codebase, its comments and the source strings are
English; other languages live in `locale/`.

The tests and a development server run on PostgreSQL, as production does:
`make db` starts the one `env/.env.dev` names, in Docker and reachable from this
machine only, and `make test` runs the suite against it (`make test TESTS=fedi`
for one app).

## License

GNU General Public License v3 — see [LICENSE](LICENSE).
