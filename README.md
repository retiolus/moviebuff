# MovieBuff

MovieBuff is a Django-based web application that allows users to manage their movie watchlists, track watched movies, and share reviews with other users. It integrates with ActivityPub for federated social features, enabling users to follow each other and share activities across different servers.
## Installation

1. (Optional) create and activate a virtual environment.
2. Install dependencies:

   ```bash
   pip install -r requirements.txt
   ```

   To run the test suite, install the development dependencies instead:

   ```bash
   pip install -r requirements-dev.txt
   ```

## ActivityPub Interoperability

MovieBuff exposes ActivityPub collections for the [Outbox](docs/activitypub/activitypub.html#outbox), [Inbox](docs/activitypub/activitypub.html#inbox) and [Followers collection](docs/activitypub/activitypub.html#followers) as defined in ActivityPub §5.1–§5.3. These endpoints allow federated servers to deliver and retrieve activities.

### What an account looks like

An account is served as an ActivityStreams `Person` at its actor address, built
in one place (`fedi/actors/document.py`) so that the document fetched from that
address and the one sent out when a profile changes are the same document.

```json
{
  "@context": [
    "https://www.w3.org/ns/activitystreams",
    "https://w3id.org/security/v1",
    {
      "mb": "https://moviebuff.example/ns#",
      "toot": "http://joinmastodon.org/ns#",
      "schema": "http://schema.org#",
      "PropertyValue": "schema:PropertyValue",
      "value": "schema:value",
      "discoverable": "toot:discoverable",
      "indexable": "toot:indexable"
    }
  ],
  "id": "https://moviebuff.example/users/alice",
  "type": "Person",
  "preferredUsername": "alice",
  "name": "Alice B.",
  "summary": "<p>Watches too much noir.</p>",
  "url": "https://moviebuff.example/users/alice",
  "published": "2026-01-04T18:22:31+00:00",
  "inbox": "https://moviebuff.example/users/alice/inbox",
  "outbox": "https://moviebuff.example/users/alice/outbox",
  "followers": "https://moviebuff.example/users/alice/followers",
  "following": "https://moviebuff.example/users/alice/following",
  "discoverable": true,
  "indexable": true,
  "manuallyApprovesFollowers": false,
  "endpoints": { "sharedInbox": "https://moviebuff.example/inbox" },
  "publicKey": {
    "id": "https://moviebuff.example/users/alice#main-key",
    "owner": "https://moviebuff.example/users/alice",
    "publicKeyPem": "-----BEGIN PUBLIC KEY-----…"
  },
  "icon": { "type": "Image", "mediaType": "image/png", "url": "https://gravatar.example/…" },
  "attachment": [
    { "type": "PropertyValue", "name": "Website",
      "value": "<a href=\"https://alice.example\" rel=\"me nofollow noopener\">https://alice.example</a>" }
  ],
  "mb:software": "moviebuff"
}
```

`name`, `summary` and `attachment` come from what the member wrote in Settings;
the bio is stored as text and escaped here, so nothing a member types reaches a
peer as markup. `icon` states a `mediaType` only when the address says what it
is — a Gravatar URL carries no extension and serves whatever was uploaded.
`discoverable` and `indexable` both follow the "let other servers find my
account" switch. The same address answers HTML to a browser; the response
carries `Vary: Accept`.

When a member edits any of that in Settings, an `Update` carrying the whole
document goes to their followers (ActivityPub §6.3) — the whole document,
because an `Update` replaces the object it names and half a profile would show
as half a profile. Editing something a peer holds no copy of, such as the
interface language, sends nothing, and neither does an account whose federation
switch is off. The `Update` is a push, not a record: it is written only when
there is a follower to deliver it to, since the same document is always
available from the actor address.

The same thing arriving is read the same way. An `Update` whose object is an
actor type (`Person`, `Service`, `Group`, `Organization`, `Application`) and
whose id is the sender's own replaces what is held for that account — its name,
its bio, its picture — on the stored profile and on every follower row pointing
at it, and drops the cached copy of its document. It is not filed as a post. A
`Delete` naming the sender rather than one of their notes is an account that has
gone: the stored profile goes with everything cascading off it, both directions
of the follow go, the marks they left here go, and their replies are tombstoned
so the same `Delete` arriving twice is answered without a lookup.

A `Block` from a peer (ActivityPub §7.5) severs the relationship in both
directions at once — they stop receiving what the member posts, and the member
stops following them — and is recorded, so a follow sent afterwards is refused
here with a message rather than left pending against a server that will never
answer it. It is never answered: a `Block` is a statement, not a request. An
`Undo` of one lifts it; the follows it severed do not come back. Blocking *from*
here is not implemented — there is no way for a member to ask for one.

Not implemented yet: `Move` (account migration — the `alsoKnownAs` and `movedTo`
properties are neither published nor read), and locked accounts, which is why
`manuallyApprovesFollowers` is stated as `false` rather than made a setting.

### ActivityStreams examples

MovieBuff invents no activity type. Everything it publishes is a `Create` — or
an `Update` when a viewing is edited — whose object is a `Note`, so a server
that knows nothing about movies still shows something readable. What makes it a
movie is the `movie` extension on the note, described in
[docs/README.md](docs/README.md), and the `tag` entry pointing at the movie
itself.

**A viewing, rated and reviewed**

```json
{
  "@context": ["https://www.w3.org/ns/activitystreams"],
  "id": "https://moviebuff.example/activities/<uuid>",
  "type": "Create",
  "actor": { "id": "https://moviebuff.example/users/alice", "type": "Person" },
  "to": ["https://www.w3.org/ns/activitystreams#Public"],
  "cc": ["https://moviebuff.example/users/alice/followers"],
  "published": "2026-08-11T09:15:00+00:00",
  "object": {
    "id": "https://moviebuff.example/notes/<uuid>",
    "type": "Note",
    "attributedTo": "https://moviebuff.example/users/alice",
    "url": "https://moviebuff.example/notes/<uuid>",
    "content": "Watched <a href=\"…/movies/details/123/\">Stalker (1979)</a> on 2026-08-10.<br>Rated 4.5/5 ⭐️⭐️⭐️⭐️½<br><p>Still the slowest hour I would happily lose again.</p>",
    "published": "2026-08-11T09:15:00+00:00",
    "startTime": "2026-08-10T21:30:00+00:00",
    "movie": { "tmdb_id": 1398, "imdb_id": "tt0079944" },
    "tag": [
      { "type": "Movie", "href": "https://moviebuff.example/movies/details/123/", "name": "Stalker (1979)" }
    ],
    "rating": 4.5,
    "review": "Still the slowest hour I would happily lose again.",
    "relatedWith": [
      { "id": "https://moviebuff.example/notes/<uuid>#status", "type": "Status", "status": "complete",
        "withRegardTo": "https://moviebuff.example/movies/details/123/",
        "attributedTo": "https://moviebuff.example/users/alice",
        "href": "https://moviebuff.example/notes/<uuid>", "published": "2026-08-11T09:15:00+00:00" },
      { "id": "https://moviebuff.example/notes/<uuid>#rating", "type": "Rating", "value": 4.5, "best": 5, "worst": 0,
        "withRegardTo": "https://moviebuff.example/movies/details/123/",
        "attributedTo": "https://moviebuff.example/users/alice",
        "href": "https://moviebuff.example/notes/<uuid>", "published": "2026-08-11T09:15:00+00:00" },
      { "id": "https://moviebuff.example/notes/<uuid>#comment", "type": "Comment",
        "content": "Still the slowest hour I would happily lose again.",
        "withRegardTo": "https://moviebuff.example/movies/details/123/",
        "attributedTo": "https://moviebuff.example/users/alice",
        "href": "https://moviebuff.example/notes/<uuid>", "published": "2026-08-11T09:15:00+00:00" }
    ],
    "attachment": [
      { "type": "Document", "mediaType": "image/jpeg", "url": "https://image.tmdb.org/…", "name": "Poster: Stalker" }
    ],
    "likes": { "id": "https://moviebuff.example/notes/<uuid>/likes", "type": "Collection" },
    "shares": { "id": "https://moviebuff.example/notes/<uuid>/shares", "type": "Collection" }
  }
}
```

**A movie added to a watchlist** — the same envelope, with a note whose
`content` reads `Added <a href="…">Stalker</a> to watchlist` and which carries
the `movie` extension but neither `rating` nor `review`.

### Talking about the same movie as another server

Every instance numbers its own catalogue, so the address a peer writes into a
note names a movie here only by accident. Reading an id out of a foreign address
is therefore refused outright, and identity is established three ways instead,
cheapest first.

The `movie` extension carries `tmdb_id` and `imdb_id`. That settles it between
two servers reading the same catalogues, which is most of them, and costs
nothing.

When it does not, the note's `tag` points at the movie itself. The same address
answers with the movie when asked for ActivityStreams, and that document lists
where the movie is catalogued outside the Fediverse together with every address
it has already been paired with:

```json
{
  "id": "https://moviebuff.example/movies/details/123/",
  "type": "Movie",
  "name": "Stalker",
  "release_date": "1979-05-13",
  "imdb": "tt0079944",
  "tmdb_id": 1398,
  "cover_image_url": "https://image.tmdb.org/t/p/w500/poster.jpg",
  "image": { "type": "Image", "url": "https://image.tmdb.org/t/p/w500/poster.jpg" },
  "external_resources": [
    { "url": "https://www.themoviedb.org/movie/1398" },
    { "url": "https://www.imdb.com/title/tt0079944/" },
    { "url": "https://peer.example/movies/details/7/" }
  ]
}
```

The poster is named twice on purpose: `image` for a reader of ActivityStreams,
`cover_image_url` for a catalogue, which reads a bare address and would
otherwise import the film without its jacket.

`Movie`, `imdb` and `external_resources` are spelled the way NeoDB spells them,
because identity is the one thing two catalogues must agree on and a private
vocabulary for it agrees with nobody. Interoperability with a running NeoDB
instance has not been tested.

Resolving a peer's address tries this server's own pages, then addresses already
paired with a movie, and only then the network — and the network only while
ingesting, never while rendering a page. Since a peer republishes the pairings
it holds, one of them may be an address here, which settles the question without
matching identifiers at all; each new pairing is kept, so agreements between two
servers accumulate into one identity across all of them.

An address taken out of a payload is checked before it is dialled: HTTPS only,
every address the name resolves to has to be global, redirects are refused, the
reply is size-bounded, and a document is only trusted to speak for the address
it was fetched from.

### What a mark says to a catalogue

A `tag` entry says which work a note is about; it says nothing about what was
done with it. The mark itself travels beside it in `relatedWith`, broken into
the statements a catalogue files separately:

- `Status` — where the work now stands, always present. Its `status` is one of
  `wishlist`, `progress`, `complete`, `dropped`.
- `Rating` — only when a grade was given, carrying `value` with the `best` and
  `worst` of the scale it was given on. A reader that finds no bounds assumes
  its own, which turns a 3.5 out of 5 into a number nobody meant; MovieBuff's
  scale is unchanged, it is merely now declared.
- `Comment` — only when something was written.

Each piece names the work in `withRegardTo`, is attributed to the same account
as the note, and carries the note's `published` and `updated`, so a server
holding two versions of a mark can tell which is the newer.

Films and shows are broken up by the same code, and a film's `Status` now says
`complete` or `wishlist` the way a show's always has. The older `movieAction`
(`watched` / `watchlist`) is still published beside it, unchanged, because
MovieBuff peers already read it.

A note names exactly **one** work. A catalogue finding two entries in `tag`
cannot tell which the mark is about and drops the note whole, so a season's
mark names the season and never its show as well.

**Known loss:** a catalogue peer that refuses `TVEpisode` on ingestion — NeoDB
does — records nothing for an episode mark. Marks at show and season level
arrive normally. MovieBuff does not paper over this by publishing an episode
mark at season level: that would tell the other server something the member
never said.

The same pieces are read on the way in. A note that says nothing in MovieBuff's
own fields but carries its mark in `relatedWith` is filed here all the same: the
`Status` says which shelf the work is on, the `Comment` — or a `Review` — is
what was written about it, and the `Rating` is rescaled from the `best` and
`worst` it declares, so a grade out of ten arrives as the grade out of five it
stands for instead of being dropped for being off a scale it never claimed to be
on. A peer that sends one piece where another sends a list is read the same way,
and a note that names its work nowhere but in `withRegardTo` is resolved by that
address, through the same identity work as any other.

Either shape is read wherever a peer may send one: NeoDB writes its `tag` as a
bare object and its `relatedWith` as a list, and a note read only the way this
server writes one is a note whose work, or whose mark, went missing without a
word. Its catalogue entries are asked for as `application/activity+json` — the
profiled `ld+json` gets a web page from them — and read for the title they
spell `title` rather than the `name` ActivityStreams asks for.

A series resolves the same way a film does, through the address the catalogue
lists for it: TMDB's, which names the show and the season in one, so a season
somebody marked there is filed under the season here and the card opens on this
server. An episode is left unresolved — a catalogue's episode entry names no
series, only the entry above it by a number of its own — which is the same
boundary their side draws on the way in.

An account on such a server gets a page here like a sibling's: its shelves, what
it has watched, what it means to watch, and the marks behind them, read from its
outbox because its posts are marks this server can file. A server says it keeps
a catalogue by advertising the `neodb` protocol in its NodeInfo. Only what this
catalogue holds crosses over — a catalogue keeps books, records and games as
well, and a mark about one of those is not stored, not shown and not counted —
and the page says as much rather than passing for the whole of somebody's
account.

### Reviews from other servers

A viewing delivered by an account somebody here follows is filed against the
local movie as it arrives, and a viewing with something written under it appears
on that movie's page under the reviews written here, with the handle that wrote
it and a link back to the note on its own server. A note carrying nothing but a
grade is not listed there — it is a rating, and the page says it as one.

Their grades are averaged apart from the members'. The two are not the same
measurement: ActivityPub delivers only what the accounts this server follows
publish, so a federated average covers what happened to reach here and claims
nothing more.

Entries are keyed on the note's object id, not on the activity that carried it.
An edit arrives as an `Update` with a fresh activity id naming the same object,
so it replaces the entry; a `Delete` removes it; and an edit that takes away
both the grade and the text drops it rather than leaving an empty review behind.

Only what arrives from now on is filed this way, so a server that already holds
delivered viewings files them once with
`python manage.py backfill_remote_reviews`. It can be run again safely, and
`--fetch` lets it dereference the movies it could not resolve from the
identifiers alone.

### Follow and subscribed timeline

Any ActivityPub actor can be followed, whether or not the remote server runs MovieBuff. The relationship is recorded straight away as *pending* and the `Follow` is handed to a worker, so the answer never waits on the remote server; the request carries a stable id that is reused across retries and referenced by a later `Undo` (ActivityPub §6.10). It becomes *accepted* when the `Accept` arrives, and is dropped on `Reject`. An inbound `Undo` of a `Follow` removes the follower. Unfollowing — or withdrawing a request that is still pending — drops the local relationship immediately and delivers the `Undo` in the background, so an unreachable server can never keep a member subscribed.

The `Accept` and the `Reject` going the other way quote the whole `Follow` they settle rather than naming it by id. ActivityPub §7.5 allows either, and Mastodon reads both, but Bookwyrm turns `object` into a request of its own before answering it and a bare id has nothing to turn — quoting the activity is the one form every peer can read.

The follow button shows those three states in words and refreshes itself for two minutes while a request settles, through `GET /users/<username>/follow-state` and `GET /remote/<host>/<username>/follow-state`, which return the button on its own. Without JavaScript the same forms post normally and redirect.

`GET /users/<username>/followers` and `GET /users/<username>/following` answer both audiences on the one URL, as ActivityPub §3.2 intends: a peer asking for `application/activity+json` gets the `OrderedCollection` it always got, a browser gets the same accounts as a page. Each row names the account, links to its profile and carries its own button, so somebody can be unfollowed from the list without going to find them first. A request nobody has answered yet is shown to the member who made it and to no one else, which is also what the JSON publishes. The lists refuse to poll: one pending row asking for its own state every three seconds would turn a page into a burst of requests, so a list says where a request stands and leaves it there until the page is asked for again.

When the remote server does not run MovieBuff, its profile page shows only the account itself — display name, handle, avatar and bio, sanitized through an allowlist — and hides the tabs, because MovieBuff cannot read those posts as viewings. This applies to the profile page. Notes such an account delivers to the inbox are still stored and still appear in the subscribed timeline of whoever follows it, rendered as the plain notes they are.

### Getting a followed account's data

ActivityPub only delivers what an account publishes *after* the follow is accepted, which leaves a profile you have just followed looking empty. Mastodon lives with that; MovieBuff does not, because a movie log with no history is useless.

When an `Accept` arrives, a worker reads the account's Outbox once and stores the `Create` and `Update` activities carrying a `Note`. The walk is bounded — three pages, sixty items, one megabyte per page, ten second timeout — follows `first` then `next`, refuses any page that leaves the actor's own host or that does not answer with an ActivityStreams content type, and stops if a collection points back at a page it already read. An activity whose id is not on the author's host is discarded, so an Outbox cannot publish under someone else's name. It runs again at most every six hours, and a profile page that has never been synced asks for one.

Only a server that advertises MovieBuff through NodeInfo has its Outbox read: another server's posts are not viewings, and presenting them as such would be wrong. Its profile — display name, handle, avatar and bio — is still kept and shown.

After that, notes arrive by delivery: `Create`, `Update` and `Delete` are accepted on the inbox from accounts somebody here follows, and ignored from anyone else. Rows are keyed on the activity id, so the same delivery twice leaves one row, and a `Delete` removes the note it names.

Most of those arrive at `POST /inbox`, the shared inbox, which every peer prefers because one copy there stands for the whole server (ActivityPub §7.1.3). Working out who a copy is for takes three questions, and a delivery belongs to the accounts any of them names: who it **addresses**, meaning an account written into `to` or `cc`; whose **audience** it addresses, meaning the public collection or the sender's own followers, which stand for everyone here who follows them; and what it is **about**, since a `Follow` and the `Accept`, `Reject` or `Undo` that answer one carry no addressing whatsoever, and a `Like` or an `Announce` names the note it marks rather than the account that wrote it. None of that dereferences a remote address: a collection URL arriving in a request is a name to read, never one to dial. One delivery costs its sender one turn of the inbox rate limit however many accounts it reaches, or a peer with an audience here would lock itself out on a single post.

Notes gathered this way feed the "subscribed" timeline and the remote profile's Activity, Watched and Watchlist tabs, deduplicated by object identifier. Local activities in that timeline are filtered to public and followers-only; remote ones are shown as received, since a remote server sends only what it has decided we may see.

A peer's posts are ordered by **when the note says it was written**, never by when this server stored it. The two are not merely different, they run in opposite directions: an outbox is served newest first, so a walk that reads one stores the newest post first and the oldest last, and ordering by arrival turns an account's history upside down — a post from last week sitting above one from this morning. The written time is read off the note as it arrives and kept in a column of its own, capped at the moment the row landed here, because a note claiming to have been written tomorrow is one this server has already disproved by holding it today. A post that names no time at all falls back to its arrival, which is the closest we can get. Posts of this server's own are ordered by their own creation, which is when they were written.

A `Like` or an `Announce` on a local note is kept whoever left it — somebody who likes a post is not somebody this server follows — and published by the note's `likes` and `shares` collections (ActivityPub §5.7 and §5.8). A mark naming a note this server does not serve is acknowledged and dropped, so the collections cannot be filled with marks on objects nobody here published; the same mark twice leaves one row, keyed on its id; and an `Undo` takes back only what its own sender left.

An `Announce` naming a post on some *third* server is not a mark on anything of ours — it is the boost itself, and it reaches the timeline of everyone who follows the account that sent it. Four things are true of one that is kept:

- **The post is read from its own address**, never from a copy the boost carried. An `Announce` is not a licence to publish under the name of the account it names, and an embedded object is whatever the booster's server chose to write. The author it claims must live on the same host as the post, or the boost is dropped.
- **It is stored under whoever wrote it**, not under whoever passed it on, so a page of somebody's films holds what they watched. The card names the author, and says above it who shared it.
- **Only a note that marks a title is kept.** A boost carries whatever its author felt like boosting; a movie log is not a place to store strangers' posts about anything at all, and one about nothing we catalogue is acknowledged and dropped without being stored.
- **Nobody's reading list arrives unasked.** The account that sent it has to be one somebody here follows, and that is checked before any fetch — otherwise a stranger could make this server dial an address of their choosing. A post by an account the reader already follows is left out of their timeline, since it reaches them attributed to its author anyway.

An `Undo` of the `Announce` drops the boost and leaves the post, which was never the booster's to withdraw. A `Delete` from the author drops both.

### Answering, liking and boosting from here

The same three verbs go the other way. `POST /posts/like`, `POST /posts/boost` and `POST /posts/reply` are the endpoints behind the strip of controls under every post, and each refuses any note this server does not already hold — otherwise a form field would be choosing the address the server signs a request to.

- A **`Like`** is addressed to the account the post is attributed to and to nobody else. Its id is a fragment of the actor document (`<actor>#likes/<uuid>`), the form Mastodon mints and peers send us; it is never dereferenced, only named by the `Undo` that takes it back.
- An **`Announce`** is a post of its own: `to` the public collection, `cc` the sender's followers and the original author, carrying a `published` time — a server handed one without it has nowhere to file it. It is delivered through the same retrying fanout every post uses, and appears in the actor's outbox.
- A **reply** is a `Create` carrying a `Note` with `inReplyTo`, addressed `to` whoever wrote the thing being answered — which is not the thread's owner once an answer answers another answer — with the thread's owner in `cc` beside the public collection. It carries a `Mention` tag for each of them: addressing alone puts the answer in an inbox, but Mastodon builds the notification out of the tag, so without it the answer arrives and is never shown. It is delivered to each named account, not fanned out to followers, and it is filtered out of the timelines and the profile pages: an answer is read under what it answers.

Taking a mark back sends the `Undo` that names the activity that made it (ActivityPub §7.12), to the same recipients; an `Undo` of an `Announce` also marks the boost deleted so it stops being served.

Every note this server publishes — a viewing, a watchlist entry, a show, and an answer, which is a note like any other — names three collections, and each is served:

- `GET /notes/<uuid>/likes` — ActivityPub §5.7, the `Like` activities peers sent for it.
- `GET /notes/<uuid>/shares` — ActivityPub §5.8, the `Announce` activities.
- `GET /notes/<uuid>/replies` — the answers to *that* note: an answer to an answer belongs to the collection of the answer it names, not to the one at the root. The entries are addresses rather than the answers themselves, because most of a thread was written on other servers and serving their words from ours would be republishing them under our name. This is what a server that comes across one of our posts follows to find the conversation under it; without it, every post of ours read elsewhere as one nobody had said anything about.

All three answer only to an ActivityStreams `Accept`, and only for a note this server actually published.

A post that came from another server is drawn on a page of this one, at `/posts/<id>`, which is what "open on this server" opens and what a reply or a like of ours hangs from. The page names the original as its `rel="canonical"` and says plainly that only the part of the conversation that reached this server is shown. Counts under such a post are what this server knows — its own members' marks, plus what peers delivered here — and not what the original server would show.

**A link is a way in.** Pasting an address into the search field opens what stands at it rather than looking for a film by that name. A post of ours answers at its own address, and a peer's at the `/posts/<id>` page minted for it when it arrived — matched both by the identifier it carries and by the address it tells a reader to open, because most servers give a note one of each and it is the second that ends up in a clipboard. A catalogue's address for a film or a series — NeoDB's, TMDB's, IMDb's — opens the title itself: what this server already holds is recognised out of its own tables, from its own page for it, from a pairing worked out when a mark came through, or from a catalogue number legible in the address. Only an address none of that recognises is asked what stands at it, through the same bounded fetch a mark arriving from that catalogue is read with, no more than ten such lookups a minute per client, and nothing that turns out not to be a film or a series comes back with a page. A post nobody here ever received still has none: the search says so rather than dialling a stranger's server for it.

What somebody pastes is rarely what a server minted. An address comes back from a browser's bar with a slash on the end, from a share sheet with words added to count the sharing, from a page with the fragment it was scrolled to, and from a keyboard with no scheme at all. All of those name the same thing, and every one of them defeats an exact match — so an address is looked for under each spelling that means the same thing, the one that was pasted first. A few words that merely look like an address are checked the same way and then searched for as the title they probably are, because reading a query generously may gain a reader a post but must never cost them a search.

## Installable web app

Every page advertises a web app manifest and registers a service worker, so MovieBuff installs from the browser and opens full screen from the home screen of a phone. It starts at `/`, which sends whoever is signed in to their own page and shows everyone else the landing page. Three endpoints serve it:

- `GET /manifest.webmanifest` — name, colours, icons, screenshots and the launcher shortcuts, in the language of the request. The shortcuts are read from the same description of the navigation as the bar itself, so the two cannot drift apart.
- `GET /sw.js` — the worker, rendered from the running configuration and served with `Service-Worker-Allowed: /` so that it controls the whole site.
- `GET /offline/` — what a reader sees when they ask for a page they never opened and have no connection.

The worker precaches the stylesheets, scripts and icons under a cache name stamped with a digest of those files, so a deployment invalidates it by itself. Visited pages and remote posters are kept as they are read. Never kept: `/admin/`, sign-in, sign-out, registration, settings, password change, and the machine-readable endpoints `/.well-known/`, `/nodeinfo/`, `/inbox` and `/stream` — stale copies of those are private, useless, or actively wrong. The page cache is emptied whenever someone signs in or out. A new release is announced to open tabs, which reload on demand rather than under the reader's feet.

Icons, favicons and the iOS launch images all come from one description of the mark:

```bash
python manage.py generate_pwa_icons
```

That command needs Pillow, which is in `requirements-dev.txt`; its output is committed, so a deployment only runs `collectstatic`. The two screenshots the manifest offers to the install dialog are captures of the running site and are replaced by hand when the interface changes.

## External ratings

A film's page carries a strip of outside scores beside the members' own — Rotten Tomatoes' critic and audience scores, IMDb, Metacritic and Trakt. They come from public, account-free endpoints (Rotten Tomatoes' own search index and the Radarr project's rating feed), so no key is configured for them. The page never waits on them: the TMDB score already on the row shows at once, and the rest are fetched out of the render through a small HTMX request and cached — a reader without script still sees the TMDB score. A source that cannot be reached, or a title it does not know, simply leaves its badge off.

The same strip is drawn on a show — Rotten Tomatoes and TMDB, all a series is scored by that way — and on an episode, which takes the TMDB episode score. A season, which no source rates on its own, shows none.

## What a title is

Beside the scores, a film's and a series' page carry a **details panel**: the flat record TMDB keeps on a title. A film gives its status, its theatrical, digital and physical release dates, what it made and what it cost, its original language, the countries that produced it and its studios. A series gives its original title, whether it is anime, its status, when it first aired and when the next episode is due, how long an episode runs, its language, countries and networks.

Everything in it comes off the row the page already loaded, so it draws on the first paint — no fetch, no waiting. It fills in as pages are visited: the fields ride along with the refresh a page already makes, and no title costs an extra request. **A fact that is not known is not drawn**: a row with nothing to say is left out rather than shown empty, and a figure TMDB writes as zero is treated as unknown rather than published as "$0". Anime is read from TMDB's own keyword, the only place it distinguishes anime from animation. Country names come from TMDB and are in English whatever the reader's language.

## What a member did to a film or a series

The panel on a film's page says where the movie stands — seen, on the list, graded. Under it, **History** opens on how it got there: every action the reader took on that film, oldest first, one row per thing that happened rather than one per state. A film logged three times and then put on the watchlist is four rows, each carrying the day it happened, the grade and the review it was logged with, a link to the post it was published as, and the way to undo that one action alone.

It is a disclosure — closed until it is asked for, and it opens without script. A row links to a post only when the action wrote one and the row kept its address: a viewing has kept it for as long as viewings have federated, a watchlist entry keeps it from now on, and an entry added before that offers nothing to open rather than a dead link. So does an action nothing was published for — a member with federation off, or a watchlist entry added again inside the window that coalesces the two.

A show, a season and an episode carry the same history in their tracking card, over the two tables that record a series: each viewing, and the standing on the shelf as it was last set.

## TV shows

Alongside movies, MovieBuff tracks television. A show, its seasons and its episodes are separate pages, catalogued from TMDB the way movies are. **There is no separate TV section**: a series is not a place of its own — it is found through the one search and kept on a member's own page beside their films. A show opens at `/tv/show/<id>/`, a season at `/tv/show/<id>/season/<n>/`, and an episode at `/tv/episode/<id>/` (the old `/tv/` landing forwards to the member's page). The catalogue fills lazily and in bounded steps: opening a show reads it and its season list in one TMDB request, opening a season reads that season's episodes in one more, and nothing walks a whole series inside a request.

Finding a title is **one search for the whole catalogue**. The field at the top of every page and `GET /search/` look for movies and series together, ranked in a single list over TMDB's `/search/multi`; a `type=movie` or `type=tv` filter narrows it to one kind when the reader wants, and the `@` prefix still searches people. The movie- and show-only search addresses redirect here. A member's own page is unified the same way: the **Watched** and **Watchlist** tabs hold films and shows side by side, ordered together and marked by a small corner icon, a show sitting under the tab its shelf names.

Tracking is shaped like a movie's, carried up the tree. **Marking watched** opens a picker — the film log form with a checklist above it: a show lists its seasons, a season its episodes, each ticked when already watched and, on a first mark, every released season but the specials. A season not out yet, one with no episodes, or one still airing is left for the member to pick, and an episode still to come is never ticked even in a season marked whole. Saving logs the checked episodes and clears the rest, and the picker opens in a dialog where there is script (its own page otherwise, and an episode row's Edit loads it through HTMX). One log per member and subject carries the date, an optional half-star rating and a review; a season's or a show's rating folds in the grades below it, as a display figure only. A member also keeps a **watchlist** and, secondary to it, a *watching* or *dropped* standing — set by hand, never advanced by logging. Progress ("12 of 40 episodes") is derived from what has been logged, so a season watched through its show reads as watched with no shelf of its own; the specials are left out of a show's progress unless the member opts in. **A mark speaks for what had come out on the day it was made.** Ticking episodes one by one is the ground truth, but a series logged from a list that knew nothing about episodes ticks none of them, and reading that as "none seen" put a bare "0 of 4" under a Watched badge. So a mark claims everything already out that day — never anything that had not aired, so a run still airing is not claimed to its end — and what came out afterwards is the difference the nudge names. A show finished before a new season aired is nudged rather than left reading complete, and a subject with nothing to catch up on shows its badge without a bar that contradicts it.

**A season is dated by the day it was finished, not the day it was marked.** A run still airing can only be marked as far as it has aired, so a member who marks a season part-way through finishes it weeks later, one episode at a time — and the viewing went on saying it was watched the day they started, here and on every server the note had reached. Logging the episode that completes a season now moves that season's viewing to its day, and the note is rewritten in place, so a peer receives an `Update` of the mark they already hold rather than a second viewing of the same season. The same rule runs one level up for a show. Only a viewing the member already holds is moved, and only forwards: ticking an episode is not a way of claiming the season, a season logged after its last episode was seen keeps the day the member gave it, and an import — which promises to touch nothing already recorded — moves nothing.

A TV mark federates the way a film's does, and a binge travels as **one note, not one per episode**: marking a season or a show logs a single subject-level viewing — the analogue of a film's `Watched` — while the episodes under it are ticked off silently. The note carries the standing as a `watchState` (wishlist/progress/complete/dropped) and a viewing's `startTime`, and the show, season or episode is served as a `TVShow`/`TVSeason`/`TVEpisode` object (NeoDB's types) at its own address when a peer asks for it that way. A note resolves to the same subject on any server by the show's TMDB id and the season and episode numbers laid over it, so a mark from an account someone here follows is filed under the local subject and shown on its page under "From other servers" and in the subscribed feed. Taking a mark back at the level that published it deletes that note; clearing a child only drops a silent tick, so the parent's note stays. Each side leaves the other's notes alone: a film note is not a TV mark, and the fanout obeys the same per-member federation switches. TMDB stays the only catalogue source.

## Importing a history from elsewhere

A member can bring what they have logged on another service onto their account, from **Settings → Import**. Three sources are read today — a **Letterboxd** export (the ZIP of CSVs their settings page hands out), a **MyAnimeList** export (the XML their profile hands out, gzipped or not) and a **Jellyfin** library (the JSON a member's own server answers with when they ask it for their items, saved out of a browser) — and adding a fourth is one module and one line in the registry: a source knows a file format and nothing about this catalogue, the rest of the pipeline knows this catalogue and nothing about file formats.

**Nothing is written until the member has looked at it.** The file is read into a proposal, one row per title, and every title is looked up: first by an identifier already paired here, then by TMDB's own number when the source carried one — a library from a media server does — then, for an anime list, through the anime-lists correspondence table, which turns a MyAnimeList number into a TMDB anchor and files the pairing so the next import reads it back; and last by title and year, asked of TMDB. Whichever answered, a row that named a season of a series is narrowed onto that season before anything is written, because the numbers a source carries name the series and never the part of it: a media server counts three episodes of season five, and landing that on the series would tick off the first three of season one. A title this server does not hold is catalogued as it is found. What was found beyond doubt arrives **ticked**; anything less arrives **unticked with its reason**, and can be put right by searching for the title by hand. The review groups seasons under their series and says when only part of one was watched.

**A source is not the last word on what a title is.** Letterboxd files everything as a film because films are nearly all it holds, so the series a member logged there arrive calling themselves films. Both of TMDB's catalogues are asked — the kind the source gave first, the other when that one has no exact answer — and a title found across the divide is offered unticked, saying so. The correction page offers both as well, since the kind is exactly what a row may have wrong. What a row *is* is what it turned out to be, and a series found under a film's name is written as a series.

The writes **complete, never replace**. A grade already given is kept over the one arriving, a review already written is kept, a date already on a viewing stands, and a shelf set by hand stays where it was put — an import fills gaps, so running one on an account already full is safe. How far a member got through a series is kept too: a show dropped at nineteen of twenty-six ticks off those nineteen. An anime list numbers each cour from one where TMDB numbers the season straight through, so a season is often two rows here; each ticks off its own stretch of it rather than both ticking the first episodes. Reading the same export twice lands on the same rows rather than doubling a diary, because a viewing records the reference the far side names it by.

Everything an import writes is a **record, not an announcement**. Each mark becomes a real note the account and its outbox serve, so a peer reading the profile finds the history there — but none of it is delivered to a follower and none of it appears in a timeline. A decade of viewings is not a decade of news.

Both long steps run on Celery, twenty-five titles at a time, each run queueing the next: a deploy or a worker restart costs one batch, and the page offers to carry on from where it stopped.

## Connecting a media server

A member can wire up the **Jellyfin** they watch on, from **Settings → Connections**, and what they watch there is logged here as they watch it. The channel is push and one-way: their server calls one address on this one, and this one never reads their library or writes to it. That address carries a secret and is the whole of the hook's authentication — the account it writes to is the one holding the secret, never the one the payload names — so it is treated like a password, and a member who has let it out replaces it, which is the only way an address that got out is taken back.

It needs the unofficial **Webhooks** plugin (`shemanaev/jellyfin-plugin-repo`), a hook in the **Default** format, and only four of its events ticked: `Scrobble`, `MarkPlayed`, `MarkUnplayed` and `Rate`. A scrobble fires once, when playback passes nine tenths of the runtime, and is the one verb that always means watched; a stop is trusted only when the user data beside it says the item was played through; a rating out of ten arrives as one out of five and **fills a gap, never replaces a grade**. Four switches say what a connection may write, and one of them is odd on purpose: the plugin says nothing at all when a member stars something, so favourites can only ever come across on a backfill. What arrives from an account on their server other than the one the connection paired with on its first event is refused — a household shares one media server.

**Every event is written down before it is understood**, the way the federated inbox already works: the hook stores the body, answers `202`, and a worker reads it — because a media server holds a socket open, retries what it thinks failed, and understanding a payload can mean asking TMDB for a title nobody here holds. Each stored event keeps a sentence about what it was about and a sentence about what became of it, including the ones passed over, so a member who ticked too many boxes in their plugin can read why nothing happened; the panel shows what could not be placed apart from the rest. A replayed event lands on the row it already wrote, since every mark carries the reference the far side names it by — one item, on one day — so the same evening arriving three times is one viewing and a genuine rewatch next month is not.

**An unmark on a media server is about a file on somebody's disk**, and never reaches a viewing the member logged by hand: only rows carrying this connection's own reference are taken back, along with the episodes such a mark swept in below it — never an episode reported in its own right, which carries a reference of its own. A viewing the member has already taken back here is left where they put it, and the panel says so rather than claiming it was already recorded. A binge goes through the same door a member's own tap does, so twelve episodes watched back to back publish one note and not twelve.

Beside the live half there is a **one-shot backfill**: this server asks theirs for their library once and files what comes back as an ordinary import, reviewed on the ordinary import page. **Nothing is dialled from the browser.** Fifty pages from an address somebody outside chose is not a thing to keep a member waiting on, so pressing the button hands the fetch to a worker and comes straight back; the panel says a fetch is on its way instead of offering the button again, and what stopped one, if one stopped, is written there in the member's own language. A fetch that never reports back — a worker killed by a deploy runs nothing that would clear the row — stops being believed after a quarter of an hour, at which point the panel says so and hands the form back; until then a second press is refused rather than arming a second key over the first. It is the only half that calls out, and it is bounded like every other outbound call here — https only, since the key travels with the request, a public address only (a name answering from loopback, a private range, carrier-grade NAT or the cloud metadata service is refused, and one record pointing inside is enough), no redirects followed, an uncompressed and capped body, a capped number of pages counted as the far side sent them, a deadline over the whole fetch, and a budget on how often one member may ask for it. **The key is never a task argument**, because an argument is written to the broker and to everything that ever copies it: it waits on the member's own row for the seconds between the button and a worker picking the job up, and is wiped before the first byte leaves this server.

## Configuration via .env

1. Copy `env/.env.example` to `.env` at the project root and edit the values.
2. Set `DATABASE_URL` to configure the database connection:

   - SQLite (default): `DATABASE_URL=sqlite:///db.sqlite3`
   - PostgreSQL: `DATABASE_URL=postgresql://user:password@localhost:5432/moviebuff`

   See [Installing PostgreSQL on Debian 13](docs/deployment.md#installing-postgresql-on-debian-13) for setup instructions.

3. The `DJANGO_ENV` variable selects the context (`development` or `production`) and toggles `DEBUG` outside of production. `DEBUG` is derived from it and is never read from the environment itself.
4. Create the schema and the translations — nothing does it for you at start-up:

   ```bash
   python manage.py migrate
   make compile-messages   # otherwise French silently serves English
   ```

   `compile-messages` needs GNU gettext (`apt install gettext`). Adding or
   changing a translated string is a separate step — see
   [docs/translations.md](docs/translations.md).

5. Start:
   - Development: `python manage.py runserver`
   - Production: `gunicorn moviebuff.wsgi`

## Broker Redis (obligatoire)

MovieBuff utilise Redis comme courtier Celery et refuse de démarrer sans
`CELERY_BROKER_URL`.

- Sans mot de passe : `redis://localhost:6379/0`
- Avec mot de passe : `redis://:<password>@localhost:6379/0`

Lancez le worker Celery :

```bash
celery -A moviebuff worker -l info
```
Pour lancer simultanément le worker et le serveur, ainsi que pour un exemple `systemd` et le monitoring Flower, consultez [docs/deployment.md](docs/deployment.md).

> Cette procédure est propre à MovieBuff : ni ActivityPub ni WebFinger ne la couvrent.

## Migration SQLite → PostgreSQL

1. Modifiez `DATABASE_URL` dans votre `.env` pour qu'il pointe vers PostgreSQL. L'extrait suivant de `env/.env.example` montre les deux variantes possibles :

   ```env
   # SQLite (par défaut)
   DATABASE_URL=sqlite:///db.sqlite3
   # PostgreSQL
   DATABASE_URL=postgresql://user:password@localhost:5432/moviebuff
   ```

   Vérifiez que les identifiants PostgreSQL dans `.env` sont valides puis appliquez les migrations sur cette nouvelle base :

   ```bash
   python manage.py migrate
   ```

2. Exécutez la commande de migration :

   ```bash
   python manage.py migrate_sqlite_to_postgres
   ```

   Cette commande applique d'abord les migrations en attente sur la base
   SQLite, puis transfère les données. Elle déclare l'alias
   `sqlite_source` à la volée, le temps de son exécution : cet alias
   n'existe pas dans les réglages et ne peut donc pas être utilisé depuis
   une autre commande.

   Elle peut tourner alors que `db.sqlite3` est encore présent, parce que
   la vérification de démarrage de `moviebuff/apps.py` s'exempte
   elle-même pour `migrate` et `migrate_sqlite_to_postgres` — elle n'est
   pas « désactivée », elle ne s'applique simplement pas à ces deux
   commandes.

   **À la fin, la commande renomme `db.sqlite3` en `db.bak`** et affiche
   `Backup at …`. Ce renommage n'est pas décoratif : c'est exactement ce
   que la vérification de démarrage attend ensuite. Tant que
   `db.sqlite3` existe, ou que `db.bak` manque, le projet refuse de
   démarrer sur PostgreSQL. Ne supprimez pas `db.bak`.

3. Après avoir appliqué les migrations, vérifiez que les données ont bien été transférées puis redémarrez le serveur.

> Cette fonctionnalité est interne : ni ActivityPub ni WebFinger ne la couvrent.

## Deployment

A step-by-step guide to configure a development or production server
(Gunicorn + NGINX) is available in [docs/deployment.md](docs/deployment.md), and
the sequence for [updating a running server](docs/deployment.md#12-updating-a-running-server)
is at the end of it.

The Celery worker is not optional in production. Every outgoing activity leaves
through it — follow requests, unfollows, the read of a followed account's
outbox, and every delivery to a remote inbox — and every inbound activity is
processed there once its signature has been verified. Stop the worker and the
site keeps serving pages while federation stops dead, without an error anywhere.

Verifying a signature means reading the sender's key, and reading it means a
request to their server while ours waits on the answer. Those keys are cached
for `FEDI_ACTOR_CACHE_TTL` seconds, an hour by default, because the cost is not
one request but hundreds: a single boost brings a few hundred servers to the
door at once, and uncached, the workers spend that minute dialling out rather
than answering. A signature the cached key denies is not refused on the spot —
the key is read again first, since one rotated since we stored it fails exactly
as a forgery does. A key just read that denies a signature ends it there.

