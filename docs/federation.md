# Federation

What MovieBuff puts on the wire, and what it does with what arrives. Written for
whoever is making another server talk to this one.

Specifications: [ActivityPub](https://www.w3.org/TR/activitypub/),
[ActivityStreams 2.0 Core](https://www.w3.org/TR/activitystreams-core/) and
[Vocabulary](https://www.w3.org/TR/activitystreams-vocabulary/),
[WebFinger](https://www.rfc-editor.org/rfc/rfc7033) and the
[`acct` URI scheme](https://www.rfc-editor.org/rfc/rfc7565).

## Endpoints

| Address | What it serves |
| --- | --- |
| `/.well-known/webfinger` | account lookup by `acct:` handle |
| `/.well-known/nodeinfo`, `/nodeinfo/2.0` | software name and version; a MovieBuff server is recognised here |
| `/users/<name>` | the actor, an ActivityStreams `Person` |
| `/users/<name>/{inbox,outbox,followers,following}` | ActivityPub §5.1–§5.3 |
| `/inbox` | the shared inbox, which peers prefer (§7.1.3) |
| `/actor`, `/actor/outbox` | the server's own actor, an `Application` named after the domain, that signs every fetch made for nobody in particular, and its outbox, always empty; always JSON |
| `/notes/<uuid>` | a note, and `/likes`, `/shares`, `/replies` beside it (§5.7, §5.8) |
| `/movies/details/<id>/`, `/tv/show/<id>/`… | a title, as a page or as an object |
| `/lists/<id>/` | a list, as a page or as its `Shelf` |
| `/lists/<id>/items` | its titles, an `OrderedCollection` of `ShelfItem`s, 100 a page (`?page=N`); a browser is sent to the list's page |

Every one of them but `/actor` and its outbox answers a browser with a page and an
ActivityStreams `Accept` with JSON. The actor document is built in one place (`fedi/actors/document.py`),
so what is fetched from the address and what is sent out in an `Update` are the
same document.

## What an entry looks like

MovieBuff invents no activity type. Everything it publishes is a `Create` — an
`Update` when a viewing is edited — whose object is a `Note`, so a server that
knows nothing about films still shows something readable in `content`. What makes
it an entry is the extension beside it.

```json
{
  "id": "https://moviebuff.example/notes/<uuid>",
  "type": "Note",
  "attributedTo": "https://moviebuff.example/users/alice",
  "content": "Watched <a href=\"…\">Stalker (1979)</a> on 2026-08-10.<br>Rated 4.5/5",
  "published": "2026-08-11T09:15:00+00:00",
  "startTime": "2026-08-10T21:30:00+00:00",
  "movie": { "tmdb_id": 1398, "imdb_id": "tt0079944" },
  "tag": [{ "type": "Movie", "href": "https://moviebuff.example/movies/details/123/", "name": "Stalker (1979)" }],
  "rating": 4.5,
  "review": "Still the slowest hour I would happily lose again.",
  "relatedWith": [
    { "id": "https://moviebuff.example/notes/<uuid>#status", "type": "Status", "status": "complete",
      "withRegardTo": "https://moviebuff.example/movies/details/123/",
      "attributedTo": "https://moviebuff.example/users/alice",
      "href": "https://moviebuff.example/notes/<uuid>", "published": "2026-08-11T09:15:00+00:00" },
    { "id": "…#rating", "type": "Rating", "value": 4.5, "best": 5, "worst": 0.5, "withRegardTo": "…", "published": "…" },
    { "id": "…#comment", "type": "Comment", "content": "Still the slowest hour…", "withRegardTo": "…", "published": "…" }
  ],
  "likes": { "id": "…/likes", "type": "Collection" },
  "shares": { "id": "…/shares", "type": "Collection" }
}
```

- **`movie`** — `tmdb_id` and `imdb_id`, both optional, sent whenever known. Our
  own spelling, read by MovieBuff peers.
- **`rating`** — `0.5` to `5.0` in half points, sent as a number. **`review`** —
  plain text, 500 characters at most; `content` carries the rendered version.
  Both appear only on a viewing, never on a watchlist entry.
- **`relatedWith`** — the same entry in NeoDB's vocabulary, which is what a
  catalogue server reads. `Status` is always there (`wishlist`, `progress`,
  `complete`, `dropped`); `Rating` only when a grade was given, and always
  declaring the scale it was given on — `worst` is `0.5`, the smallest grade a
  member can give, and not `0`, which none can: ten half stars, the same ten a
  NeoDB peer numbers 1 to 10, so a grade converts exactly either way rather than
  landing half a star low at the bottom of the scale; `Comment` only when
  something was written.
  Every piece carries `id` and `published`, names the work in `withRegardTo`, and
  is attributed to the same account as the note. A piece's `id` is a fragment of
  the note's address — dereferencing it lands on the note.
- **`tag`** names the work, and names **exactly one**: a catalogue that finds two
  works cannot tell which the note is about and drops it whole, so a
  season's entry names the season and never its show as well.
- A television entry adds **`watchState`** (the same four words) and is tagged
  `TVShow`, `TVSeason` or `TVEpisode`. A binge travels as **one note**: marking a
  season logs one subject-level viewing, and the episodes under it are ticked off
  silently.
- An evening of episodes ticked off one at a time is **one note** too, rewritten
  in place as the evening grows, and it says which episodes it covered: `tv`
  carries **`watched`**, the stretches they ran in, as
  `[{ "season_number": 1, "first": 10, "last": 19 }]`. Consecutive numbers join
  only inside one season, a stretch of one is written `first == last`, and the
  field is left off an episode's own note, where `episode_number` already says
  it. Sixty stretches is the most a note carries; past that it carries none,
  because half a run stated as the whole of one is worse than none at all. The
  same stretches are spelled out in `content` — in the `SxxEyy` notation, as
  "Watched S01E10–E19 of …" — so a server that reads no fields reads the same
  statement.
- An **episode's own note** carries **`stands`** in `tv`: one of the same four
  words, saying where the season or series holding that episode stands for the
  member. An episode is atomic and its `watchState` says only that it was seen,
  which is what the note existing says already; what a reader is shown a card
  about is the series, whose name the card carries at every level, so this is
  the standing that belongs beside that name. Carried **only** on an episode's
  note — at every other level `watchState` is already about the thing the card
  names — and left off when the member has no standing on either container.
  Like every fact a note states, it is one everyone the note reaches may read:
  a standing kept narrower than the note is said as `progress` — the episode
  shows the series under way, and no more — and an evening's `watchState` is
  `complete` only over a season finished in view of its readers.
- A television review its author marked as a spoiler carries **`summary`**
  (`"Spoiler: Severance S01E09"`) and **`sensitive: true`** — the content warning
  Mastodon, Pleroma and their kin fold a post under. Both go when the box is
  unticked, in the `Update` that says so. A peer's `summary` is read the same way
  here: its words are folded behind it, on cards and in threads.

Films and shows are broken into pieces by one module (`fedi/services/pieces.py`),
so the two cannot drift apart. The older `movieAction` (`watched` / `watchlist`)
is still published beside `Status`, because MovieBuff peers already read it.

Everything above is additive: a server that understands none of it still receives
a readable `Note`.

## What a list looks like

A list is published the way an entry is: a `Create` — an `Update` once it has
changed — of a `Note` whose `content` is what Mastodon shows, its name, what it is
for and a link. Beside it, in `relatedWith`, the list itself in NeoDB's own shape,
a `Shelf` of `ShelfItem`s (`fedi/services/list_notes.py`):

```json
{
  "id": "https://moviebuff.example/activities/<uuid>",
  "type": "Update",
  "actor": "https://moviebuff.example/users/alice",
  "to": ["https://www.w3.org/ns/activitystreams#Public"],
  "cc": ["https://moviebuff.example/users/alice/followers"],
  "object": {
    "id": "https://moviebuff.example/notes/<uuid>",
    "type": "Note",
    "attributedTo": "https://moviebuff.example/users/alice",
    "url": "https://moviebuff.example/notes/<uuid>",
    "content": "<p><strong>Films for a rainy Sunday</strong></p><p>Slow ones.</p><p><a href=\"…/lists/12/\">…/lists/12/</a></p>",
    "published": "2026-10-17T18:02:11.123456+00:00",
    "updated": "2026-11-01T19:24:17.654321+00:00",
    "relatedWith": [{
      "id": "https://moviebuff.example/lists/12/",
      "type": "Shelf",
      "name": "Films for a rainy Sunday",
      "content": "Slow ones.",
      "mediaType": "text/plain",
      "published": "2026-10-17T18:02:11.123456+00:00",
      "updated": "2026-11-01T19:24:17.654321+00:00",
      "attributedTo": "https://moviebuff.example/users/alice",
      "href": "https://moviebuff.example/lists/12/",
      "totalItems": 2,
      "first": "https://moviebuff.example/lists/12/items?page=1",
      "last": "https://moviebuff.example/lists/12/items?page=1"
    }]
  },
  "published": "2026-10-17T18:02:11.123456+00:00",
  "updated": "2026-11-01T19:24:17.654321+00:00"
}
```

- **The envelope** is NeoDB's collection: its `id` and `href` are the list's
  address, which stays the same for the list's whole life; `content` is the
  description in plain text. Never `shelfType`, which NeoDB reads as one of a
  member's own shelves.
- **Titles are named by reference**, as NeoDB names those of its own collections:
  `first` and `last` lead to `/lists/<id>/items`, 100 a page, each title a
  `ShelfItem` whose `withRegardTo` is the address our catalogue document for it is
  served at, and whose `commentText` is the note on it, sent only when there is
  one; order is array order. NeoDB retries a read it could not finish (a title it
  had yet to catalogue) with what it was first handed, so a read always walks the
  pages as they stand rather than a copy that a later change made stale.
- **A followers-only list carries its titles inline**, in `orderedItems`, while the
  activity stays under 40 KiB, measured on the bytes delivered: NeoDB reads pages
  signed as its own server, which no list kept for followers answers. Above that
  it names them by reference too.
- **`content` is stable.** It never depends on the titles, so adding, taking off,
  moving or annotating a title sends an `Update` whose text Mastodon finds
  unchanged and does not mark edited. Whether it carries the description is
  decided once from the name and the description alone: only a description past
  about 1600 emoji is left out of it, and stays whole in the envelope. A rename or
  a new description is an edit, and shows as one.
- **Dates** are to the microsecond. `published` is the list's creation, on the
  activity, the note and the envelope, so a list's post stands where the list was
  made and no change brings it back up a feed. The envelope's `updated` moves on
  every change and never backwards, because NeoDB keeps its copy unless it is
  strictly later. The note's `updated`, and the activity's, move only with its
  text, and are absent until the text first changes: Mastodon marks a post it
  fetches edited when its `updated` differs from `published`, and Takahē shows
  whatever `updated` an `Update` carries as the post's edit.
- **One `Update` about a minute after the last change.** A list is written once it
  has been still for 50 seconds, by `celery beat` every 30 seconds
  (`lists.tasks.publish_quiet_lists`), so a burst of changes is one `Update`.
- **A change of audience** is a `Delete` of the post, sent at once to the old
  audience, then a new `Create` at a new note address for the new one at the next
  sweep; the list's own address does not change. Deleting a list sends its post's
  `Delete` at once.
- **A private list goes nowhere**: its post is written, addressed to nobody, and
  read by its owner alone.
- **Lists made before lists federated** are written as records, at their creation
  date: served in the outbox and to a new follower, announced to nobody. Their next
  change is news like any other.

## Agreeing on which film

Every instance numbers its own catalogue, so an id read out of a foreign address
means nothing. Reading one is refused outright; identity is established three
ways instead, cheapest first.

1. **The identifiers on the entry** — `tmdb_id` and `imdb_id` settle it between
   two servers reading the same catalogues, and cost nothing.
2. **The address in `tag`**, which answers with the title itself when asked for
   ActivityStreams. That document lists where the title is catalogued outside the
   Fediverse and every address it has already been paired with:

   ```json
   { "id": "https://moviebuff.example/movies/details/123/", "type": "Movie",
     "category": "movie", "name": "Stalker", "release_date": "1979-05-13",
     "imdb": "tt0079944", "tmdb_id": 1398,
     "cover_image_url": "https://image.tmdb.org/t/p/w500/poster.jpg",
     "image": { "type": "Image", "url": "https://image.tmdb.org/t/p/w500/poster.jpg" },
     "external_resources": [{ "url": "https://www.themoviedb.org/movie/1398" },
                            { "url": "https://peer.example/movies/details/7/" }] }
   ```

   The poster is named twice on purpose: `image` for a reader of ActivityStreams,
   `cover_image_url` for a catalogue, which reads a bare address and would
   otherwise import the film without its jacket.

   A film, a series and a season also name who made them, in NeoDB's own
   `director`, `playwright` and `actor`: lists of plain names, never objects,
   since NeoDB checks them against a list of strings and a richer entry fails
   the whole document. They hold what NeoDB's own TMDB reader would: the
   `Director` credits, the `Screenplay`, `Writer`, `Teleplay` and `Story` ones,
   and the ten lead actors in billing order. A series names its creators as its
   directors, falling back to its directors, most episodes first, when it has
   none. An episode names nobody, since NeoDB copies no people onto one. A peer
   fills only the fields it holds nothing in yet, so these complete a record it
   could not match elsewhere and never overwrite one it could.

   `category` is NeoDB's word for the shelf a work sits on, `movie` for a film and
   `tv` for a series, a season or an episode: NeoDB takes a document without one
   for something other than a catalogue's item and refuses it, so an entry about
   it is filed against nothing.
3. **Pairings already known**, ours and the peer's. Each new one is kept, so
   agreements between two servers accumulate into one identity across all of them.

`Movie`, `imdb` and `external_resources` are spelled the way NeoDB spells them:
identity is the one thing two catalogues must agree on, and a private vocabulary
for it agrees with nobody. Resolution tries our own pages, then known pairings,
and only then the network — and the network only while ingesting, never while
rendering a page.

**An address taken out of a payload is checked before it is dialled**: HTTPS only,
every address the name resolves to has to be global, redirects refused, the reply
size-bounded as it is decoded and over within 25 seconds, headers included, and a document is only trusted to speak for the address it was
fetched from. Of the addresses it lists, only those on its own server are paired
with the film here: another server's address is that server's to pair. A film
it names that this server does not hold is catalogued only once TMDB answers for
its TMDB number, or for its IMDb number through TMDB's find, and as TMDB
describes it, never under the document's title; anything else stays unknown.
A post's own `movie` numbers name a film the same way, and the address its tag
points at is paired with that film only when it is on the post's own server.
That address and the post's other numbers are filed as the post arrives from its
author, never as a page draws it.
An id filed on another server's word (a MyAnimeList number, say) never says which
film a post or a list's title is about: only what this server established and TMDB's
answer for the anchors do, and a title with nothing else to name it waits unfiled.
That word is shown only to a person, who can check it: an import offers it unticked,
and a pasted address opens the film it names; neither pairs or files anything.
A TMDB that cannot answer (unreachable, failing, rate-limiting or refusing the
key) says nothing about the title, film or series: a list's title counts it as a
failed try, and a post's entry is left as it stood, the post kept, while a worker
tries the filing alone again with a delivery's backoff, a little over an hour in
all (`fedi.tasks.file_held_entry_task`); past that, the next edit or
`backfill_remote_reviews --fetch` files it. Only TMDB's own 404 says it holds no
such thing. A post's entry waits the same way on the document its tag points at
when that server is down, failing or slowing us (timeouts, 408, 425, 429, 5xx, or a
resolver that cannot say for now); any other answer from it is final. Each of these
reads draws on a budget of the site it asks: its own for a document on the sender's
own site, and for one that another site's note names, a second budget of ten requests
in five minutes per named site, whoever sends, which spends nothing of the first. An
address that could not answer (a connection or resolver failure, a timeout, a 429, or
a 5xx from 502 up; a 500 can come from one path) is left alone for two minutes, or as
long as its `Retry-After` asks, thirty at most, that host and port and not the rest of
its site, and what another site named failing holds only what other sites name: while
either stands the entry waits with no request made. One
note has one worker waiting on it at a time, and one site's notes set off 20 such
waits in two hours, whichever site the documents are on; a note
past that is left to its next edit, a later read of the page, or the command above,
which draws on the same budgets: run again, it files what it reported waiting.
A walk of an outbox stops at such a note instead and reads its page again once its
hosts have room, so an account with more titles new here than a budget holds loses
none of them. Above a history still being read, a walk stopped on a page that ends on
a note new here, or that left a note to read again, carries on from there and through
that history again, since a later visit would find those pages known and go past what
lies between. A page ending on a known note is taken for where the new ones end: should
that note be known out of order, the pages between it and the history stay unread until
an edit or a delivery brings their notes. Of one page, 200 notes are read.

## Who a post is for

Every post this server publishes carries one of four visibilities — the entry's
or the answer's own, see `fedi.audience.Visibility` — and is addressed the way
Mastodon writes them (`fedi.audience.addressed_as`), with whoever it names (the
person an answer answers, the author of a boosted post) in every degree:

| Visibility | `to` | `cc` |
| --- | --- | --- |
| public | the public collection | followers, named |
| unlisted | followers | the public collection, named |
| followers | followers | named |
| direct | named | — |

A list's post is addressed by the list's visibility, the same way. An entry names
nobody, so a direct one is addressed to nobody and never leaves this server; an answer that names nobody either is addressed to its author
alone, since a note addressed to nobody reads as public. A note keeps its addressing for life: an entry whose visibility moves
has its note withdrawn (a `Delete` to the old audience) and a new one, at a new
address, published for the new one — an `Update` would reach nobody new and leave
the old copy everywhere. A `Delete`, a shelf `Remove` and a profile take-down are
addressed as the post they withdraw. An evening's note taken down from the
profile stays down whatever its episodes do next, and one whose last episode
moved out of its audience is withdrawn. An answer is never wider than what it
answers, nor than the post its thread hangs from.

A `Like` is the one thing addressed to a single account, because it is not a
post: it goes to the author of the post it likes and nowhere else.

Delivery follows from the addressing rather than standing in for it. A public,
unlisted or followers-only activity is fanned out to every accepted follower,
and sent on top of that to each account it names that is not one of them; a
direct one goes to the accounts it names and to no follower. Naming the public
collection is permission to read, never a way to arrive. The verb follows the
reader: a follower a post never reached — their server was down for every try,
or they followed after it went — is sent it as a `Create`, without `updated`,
since Mastodon and NeoDB drop an `Update` of a post they do not hold. What a
server was sent is remembered past the follow it was sent for, and for the whole
server, which keeps one copy whichever of its accounts the post came for: an
account that unfollows and follows again, or another account of that server
following later, gets a post it holds as an `Update` once edited, the catch-up
sent on its follow included, since that is the only verb Mastodon applies to a
post it already has. A
withdrawal also goes to the accounts that liked, boosted or answered the post,
whose servers hold a copy because they did.

Served back, a post for fewer than everyone answers only its readers: the note's
page to its author, an accepted follower (followers) or an account it names, and
its JSON, its activity and its collections to a GET signed by an accepted
follower or by an account it names — the account that signed, never its server:
an instance actor follows nobody. The outbox lists public and unlisted posts, and
followers-only ones to an accepted follower signing; never a direct one.

Our own fetches are signed (`fedi.utils.signed_get`) over `(request-target)`,
`host` and `date`, query included — asked again without it after a `401`, for
servers that check the path alone — by a member when the fetch is for one, and
otherwise by the server's actor at `/actor`, whose
WebFinger name is the domain (`acct:moviebuff.social@moviebuff.social`), and
which no account may take. WebFinger and NodeInfo are asked unsigned. A public
list's titles are asked unsigned, and only so: NeoDB answers a signature it
cannot verify with `401` rather than as an anonymous read, and what it shows a
follower of a public collection is not what it shows everyone, which is who reads
a public list here. A post
that a signed fetch brings back naming nobody was handed to whoever signed, and
is stored as theirs alone (`fedi.audience.as_fetched`), the way a post
delivered blind is. `FEDI_SIGNED_FETCH_ENABLED=False` stops signing altogether.

A fetch is made as a member only out of band, only of the server of the post's
author, and only for a post kept to fewer than everyone that one of ours is for
— always the same one: the earliest to follow its author, or the first it names
(`fedi.services.readers`). That is the conversation under such a post, and a
refresh of such an answer, and the titles of such a list: read from the page the
list's own document names, asked as the same member and attributed to the list's
author, never from the address its post gave, which could name somebody else's
collection on the same server. The post an answer answers is asked as the server:
which member it is for cannot be known before it is read, and asking as one
anyway would tell another server who here reads what.

A signed GET is checked against a key already held (`fedi.keys`), learned from a
delivery that verified or from the actor document that publishes it, and never
fetched while the request waits: `manage.py remember_follower_keys` learns the
keys of followers from before. It has to cover `(request-target)`, `host` and
`date`, within five minutes of our clock, and the request line is read with its
query and without. Anything short of that reads as an unsigned GET, answered with
what anybody may read: a post kept from its reader is a 404 exactly like a post
that does not exist, a public one is refused only to a verified signature from
an account kept apart from its author (a block either way), suspended, or on a
suspended server, and a post taken down answers `410` only to who could read
it. That account's signed reads of the outbox, the shelves and the follow collections
come back empty. A signature that only names such an account's key, without
holding, is answered as an unsigned GET, headers included: refusing on the name
would let anyone learn whom a member blocked by naming accounts until one was
refused. An unsigned GET still reads what is open. What is read for a signer,
and every refusal, says `Vary: Accept, Signature` and `Cache-Control: private,
no-store`. A GET whose answer depends on its signature — a closed post, the
outbox — is held to `FEDI_SIGNED_GET_RATELIMIT` a minute per address, the one
`TRUSTED_PROXIES` makes out (`429` with `Retry-After`); a public object, a shelf
and a follow collection are read without one and never counted, so a refusal
there costs no budget a `429` could betray. A list's address and its titles are
the exception: they answer by the list's visibility as it stands, and every
signed read of them is counted whatever the list is, public or missing included,
because list ids are numbered in sequence and a `429` owed to some lists alone
would say which ones are for followers. A key is held only when it is filed under its owner's own address
(`…/users/bob#main-key` or `…/users/bob/main-key`), so naming somebody else's
key takes it over from nobody.

## Who a peer's post is for

A peer's post is stored once, for whoever here it reached, and read by each of
them by its addressing (`fedi/audience.py`, `fedi.selectors.readable_posts`):
public to anyone, for the author's followers to a member who follows them, and
to any account it names whatever else it says. Unlisted — public in `cc`, not
in `to` — is public kept off the timelines: absent from the feeds of strangers
and the tag pages, present on a title's page and in its thread.

- The addressing read is the activity's and its note's together. A note that
  names nobody inside a `Create` that does is taken as the `Create` addresses
  it (§6.2), so a review or an answer read off the note alone is not public
  for being bare.
- A post that reaches a member's own inbox naming nobody was sent blind: the
  sender strips `bto` and `bcc` (§6). It is stored with that member written
  back as its `bto`, and is direct to them. One fetched naming nobody was handed
  to whoever signed the fetch, and is direct to them the same way — to nobody
  here, when the server's own actor signed; fetched unsigned
  (`FEDI_SIGNED_FETCH_ENABLED=False`), it is public.
- An edit is read where it stands: the newest post about a note decides who
  may read it, so narrowing a post leaves no earlier version on show.
- Two things stay public-only: a boost (as Mastodon refuses an `Announce` of
  anything narrower; one made before the post narrowed can still be undone),
  and the `shares` collection of a note of ours, which lists only the boosts
  made in public, judged by the `Announce`'s own addressing. An answer — to a
  post, or to an answer in a thread under it — reaches no wider than that post
  and the post its thread hangs from (`fedi.services.reactions.reply_cap`), and
  starts that wide.
- An answer refreshed from its server keeps the addressing it arrived with
  when the copy fetched names nobody. Ours lives here and is never refreshed. A
  peer's public answer is asked as the server; one for fewer than everyone as a
  member it is for (`fedi.services.readers`), or not at all when none of ours
  is. Refused to that member (`401`, `403`, `404`), it is kept — they may have
  stopped following — until it has been refused three times, a day apart at
  least, over a week (`fedi.remote_state.count_refusal`); a `410` or a
  `Tombstone` says it is gone at once.
- An account the moderators suspended on its own is read as one on a suspended
  server: its deliveries are dropped once the signer is known (with a `403` at
  the door when its key is named after it), nothing is fetched from it, stored
  of it or sent to it — but a report this server passes on, which is for the
  moderators of its server — and nothing it posted is shown. A limited one is
  read as one on a limited server (`fedi.models.FediAccountBlock`).
- A post or answer a moderator removed (`fedi.models.FediRemovedPost`) stays held
  and out of sight: no feed, page, review or count reads it, a delivery or a walk
  of its thread that brings it again changes nothing, and an answer keeps its
  place in its thread, said to be removed. Its server is told nothing.
- A `Create` or `Update` from an account nobody here follows that names a member
  (a `Mention` tag and the addressing) or answers a post or answer held here is
  screened once its signature checks out (`fedi.services.spam.held_for`). It is
  held — the delivery kept, nothing of the note stored or told — when its
  `Mention` tags name at least `min_mentions` accounts of this server, its
  `name`, `summary` or `content` shows a listed word (case ignored, read as the
  note displays it, entities and tags undone) or links to an address holding
  one, or it links out from an account with no record here older than
  `new_account_hours`. A link's class counts for nothing; a link does not lead
  out when it goes to a mentioned account this server knows, to the
  `https://server/@name` page of a mentioned account on a server this one knows,
  or to a `Hashtag` tag's page on the sender's own server. Released, it runs the
  inbox's own path with the actor document verified on arrival; an `Update` of a
  held note is held with it, and a `Delete` from its author drops it. Its server
  is told nothing either way.

## Verbs

Outgoing:

| Verb | When |
| --- | --- |
| `Create` / `Update` | a viewing is logged, rated or reviewed; a title is added to a watchlist; a reply is written; a list is made or changed (one `Update` about a minute after the last change) |
| `Delete` | a viewing is taken back, or an entry's visibility changes — its note withdrawn from the old audience, then a new `Create` at a new address; a list is deleted, or its visibility changes |
| `Follow`, `Undo` of `Follow` | follow, unfollow, or withdrawal of a pending request; the id is minted once and reused across retries (§6.10) |
| `Accept` / `Reject` | an inbound `Follow` is answered — at once, or when a member who approves their followers decides — quoting the whole activity, since a bare id is not enough for every peer; a `Reject` also ends the follow of a follower the member removes |
| `Like`, `Announce`, `Undo` | a post is liked or boosted, or that like or boost is taken back (§7.12) |
| `Update` of the actor | a profile is edited |
| `Block` | a member blocks an account |
| `Delete` of the actor | an account is erased — one activity naming the person, to every follower's inbox and every inbox the member posted to directly (an answer to a named account, a reaction told to its author, a follow, a block) or that liked, boosted or answered one of their posts, never to a suspended server, never one withdrawal per post |

A delivery's signature has to cover `(request-target)`, `digest` and `date`, and
a `host` it covers is ours, whatever the request says it was sent to. The key is
read where its `keyId` says it lives: at the actor's own address
(`…/users/bob#main-key`), or published apart from it (`…/users/bob/main-key`, as
GoToSocial does) by a document naming the actor it belongs to, whose own document
has to carry the same key — which GoToSocial shows only to a signed request, so
it is read with one. A key held for an
account its server no longer serves (`404`, `410`) still reads that account's
goodbye. RSA keys only, up to 4096 bits. The `Date` is weighed against when the
delivery arrived, not when a worker got to it. A signature in a scheme not read
here (RFC 9421 alone) is turned away with `401` at the door, nothing stored, so a
sender that tries it first falls back on draft-cavage rather than believing it
was heard.

Incoming, after the HTTP signature and digest are verified and never before:

| Verb | Effect |
| --- | --- |
| `Create` / `Update` | the note is stored, **only** from an actor a local member follows, and filed against the local title; a note carrying a `Shelf` without `shelfType`, from a MovieBuff or catalogue account, is also kept as that account's list (the newer of two posts carrying one list stands for it), and an `Update` that no longer carries one forgets it |
| `Delete` | the named note is forgotten with the entry or the list filed from it, if the sender wrote it, whether or not anybody here still follows them; one naming the sender themselves forgets the account, its entries, reviews and lists, the follow either way, and tombstones its replies |
| `Follow` | a follower is recorded and an `Accept` returned, or a `Reject` if the object is not ours; for a member who approves their followers (`manuallyApprovesFollowers` on the actor) it waits, unanswered, for their decision — unless it comes from an account already following them |
| `Accept` / `Reject` | a pending relationship becomes accepted — and the author's outbox is queued for a first read — or is dropped |
| `Undo` | of a `Follow`, `Like` or `Announce`; only what its own sender left is taken back |
| `Like` / `Announce` | kept whoever left it, for a note this server published, and served by that note's collections |

Anything else is acknowledged with `202` and not acted upon. `Undo` and `Delete`
accept their object embedded or as a bare id, because implementations send both.
Rows are keyed on the activity id, so the same delivery twice leaves one row.

### Saying goodbye

An account being erased is the one thing this server has to announce about
itself, and the one announcement that cannot be made the ordinary way. The
activity, the follower rows and the private key that signs the request are all
destroyed by the same cascade that makes the farewell necessary, and nothing
posts to a peer inside a request cycle.

So it is written and **signed before the deletion** — one request per inbox,
stored whole, headers included, for the followers' inboxes and for every inbox a
direct send of the member's reached, remembered at that send because nothing
may be fetched at the erasure — and posted once the deletion has committed,
from rows that carry no foreign key to anything and therefore survive it. The
signature is what bounds the retries: a peer checks the `Date` it was signed
with, and there is no key left to sign a fresh one, so a farewell that has not
landed within the hour is given up on rather than retried into a refusal.

Said or given up on, the row is destroyed. It holds the member's own address, in
the body and again in the key its headers are signed with, and it exists because
somebody asked to stop existing here; what is kept as the record of which server
was told, and which never was, is the log line. The same reasoning sweeps the
notification lines the member raised in other people's lists, which no cascade
reaches — the column naming them there is an address, not a relation.

Who is told: followers, and those still waiting for an answer to a request to
follow — the first are who the posts were delivered to, the second would
otherwise see their request pending for good — and every account the member
wrote to directly: an answer to an account it named, a Like or a boost told to a
post's author, a follow, a block — and every account that liked, boosted or
answered one of the member's posts, whose server fetched the post to show it.
Those inboxes are remembered at the send, or at the signed reaction from the
document its signature was checked against (`FediAddressedInbox`, kept until the
account goes and shown nowhere), since nothing may be fetched at the moment the
account is being destroyed; a send or a reaction from before that left nothing
to sign for. A shared inbox stands in for
everybody behind it, taken only from the server the send went to, so a peer's
document cannot point the farewell elsewhere. A send that finds the account
already erased is not made. A suspended server is never told, and a follower the
member turned away is not either.

## Reading a followed account

ActivityPub only delivers what is published *after* a follow is accepted, which
leaves a diary you have just followed looking empty. So when the `Accept` arrives,
a worker reads the account's outbox once, treating the collection as hostile
input: at most 3 pages, 60 items, and 1 MiB per page, capped as it is decoded,
over within 40 seconds, headers included, and waited on 10 seconds at a time; HTTPS only and
every page on the host that served the actor; an ActivityStreams content type
required; `first` then `next`, stopping on a page already read; and an activity
whose id is not on the author's host is discarded, so an outbox cannot publish
under someone else's name. It runs again at most every six hours. Every request
draws on the budget the host shares with every other read of it and of its site (a
registered name and every host below it), and every second an answer takes past the
first costs a request more; a walk that runs
out carries on once the budget has refilled. A stretch stops itself between two pages
after seven minutes and carries on half an hour later, and a worker gives one stretch
ten minutes at most. A visitor who
is not signed in has accounts discovered, or their outbox read, at most
`FEDI_DISCOVER_RATELIMIT` times an hour per address (30 by default): every account
read may have hundreds of lists kept and read here. Opening a post sends a worker after
its conversation, for such a visitor as many times again, a budget of its own; past it
the post is drawn with what is held. The post a stored answer answers is asked for once
an hour at most, and 60 in an hour per site whose answers ask. These reads draw on
budgets as a document's do: a site's own for what lies on the site of the post or answer
that set the read off, however far up or down the conversation, and the second budget
for all the rest, so that a stranger's thread naming a site spends nothing of its own.

The same holds for every post kept, delivered or read, and for every answer,
including one to our own posts from a server nobody here follows: a post whose
own id is not on its sender's host, or that is attributed to somebody else, is
refused, as Mastodon and Takahē refuse it, and an entry or an answer already
filed under a post's address is changed or taken down only by the account that
wrote it.

Only a server advertising MovieBuff — or a catalogue advertising `neodb` —
through NodeInfo has its outbox read, because only those posts can be understood
as entries. Any other actor still keeps a profile (display name, handle, avatar,
bio reduced to an allowlist) and can be followed like any other.

Every such read, of a list, an outbox, a conversation or a post, can have a worker of
its own (`CELERY_PEER_READS_QUEUE`, see `docs/deployment.md` §4), so that a server
answering slowly does not make the inbox and deliveries wait behind it.

A list's titles are read by a worker, never as the post arrives: a minute after
the list last changed, `celery beat` hands it to a worker
(`fedi.tasks.read_peer_lists`), so a burst of changes is read once, and no site —
a registered name and every host below it, in any spelling of it (a dot on the
end, capitals, Unicode or punycode) — has more than one of its lists being read
at a time, queued or running, for as long as a claim lasts: ten minutes, after which
a read still waiting behind other work can be joined by another, the sweep waiting in
the same queue as the reads it hands out so that this is the exception. Of one account, 500 lists and 20 000 titles are kept at most, of one
site 5000 lists and 100 000 titles, and a list beyond is kept as a post. Inline titles
are taken as they come; a list naming its pages is walked under the same rules as
an outbox, with 20 pages and 1000 titles at most, every page on the
actor's host and every request within its budget, as the member a followers-only or
direct list is for, and not at all when no member is. A failed walk changes
nothing and is tried again later, three times in all. Each title is then looked
up once: ours, an address already paired, or the document at the address, read
only on the list's own server; a title
that cannot be looked up, whatever the reason, is tried three times and given up,
and holds up none after it. A walk or a look-up is counted as a try before it is
made, so one its worker is stopped in counts too. A read starts no request past
two minutes, walk and look-ups together, what is left coming a minute later, and
one that outlives three minutes is stopped; it holds its list from the moment it starts rather than
from when it was queued, so that no list is ever read twice at once. Only films and whole series are kept; anything
else on the list is counted (`fedi.services.remote_list_reading`). What was read
is shown on the account's page here, under Lists, each list read like a shelf
and drawn from what is held, never fetched as it is read (`fedi/views_lists.py`);
what was left out, what could not be read and what is still being read are
counted on the list's page.

A public list whose author nobody here follows is asked after, since no `Delete`
of theirs reaches this server: drawing it — its page, the Lists tab, a card — has a
worker read its post again, signed as this server, within the host's budget and
at most once a day whatever the answer (`fedi.swr.schedule_list_checks`,
`fedi.services.refresher.refresh_list_note`). A `404`, a `410` or a `Tombstone`
forgets the list and its post; a post still there is kept as it now reads, so a
narrowed one narrows the list. Any other answer, a `401` or a `403` included,
leaves it as it is until the next day. A list kept for fewer than everyone is
never asked after: its server refuses this one whether it stands or not, and its
`Delete` reaches the members it is for.

Posts are ordered by **when the note says it was written**, capped at the moment
they arrived here — an outbox is served newest first, so ordering by arrival turns
an account's history upside down.

## Known limits

- **An episode entry is a loss with a catalogue peer** that refuses `TVEpisode` on
  ingestion, as NeoDB does. Show and season entries arrive normally. MovieBuff does
  not paper over it by publishing an episode entry at season level: that would tell
  the other server something the member never said.
- **A remote average is what reached us.** Grades from other servers are averaged
  apart from the members' own, because ActivityPub delivers only what the accounts
  this server follows publish.
- **Only films and series cross over.** A catalogue keeps books, records and games
  as well; an entry about one of those is not stored, not shown and not counted, and
  the page says so rather than passing for the whole of somebody's account.
- **An unlisted list is public on NeoDB.** NeoDB files a post with the public
  collection in `cc` as public, and shows a title's public collections on the
  title's page, to visitors who are not signed in too. Mastodon keeps it unlisted.
- **A public NeoDB collection kept from anonymous readers is shown without its
  titles**, which the list's page says could not be read from its server: NeoDB
  answers it only to a signature, and what it answers a follower is theirs alone.
- **A followers-only list too big to go inline reaches NeoDB without its titles.**
  NeoDB reads the titles of a list sent by reference signed as its own server's
  actor, which follows nobody, so the pages answer it as they answer anyone.
- **A followers-only list changed within minutes of a send NeoDB could not read
  whole can come back older there.** When a title it had yet to catalogue holds
  up a read, NeoDB retries five and ten minutes later with the titles that send
  carried (`_maybe_retry`, `journal/jobs/list_sync.py`), and replaces its copy with
  them whatever arrived since: a title taken off comes back, or an older order or
  note, until the list next changes. The retry ought to stand down once its copy
  has moved past the post it was queued for; that is NeoDB's to fix. Public and
  unlisted lists, named by reference, are walked again as they stand.
- **NeoDB files what arrives at the top of its timelines**, whatever its date: a
  list moves up there on a change of audience, on a follower's first sight of it,
  and on a new follower's catch-up.
- **Takahē lowercases `to` before comparing it with the followers address it
  stored**, which keeps a username's case: a followers-only list, or entry, of an
  account whose username has a capital is shown to its owner alone on NeoDB.
- **A withdrawal reaches followers and the accounts that reacted**, and so does
  an erased account's farewell, but neither reaches a server that holds a copy
  only because somebody there follows a booster or read the author's outbox. A MovieBuff server asks after a list it holds that way once a
  day while it is shown; any other server keeps its copy as it was.
- **With federation off for a member**, a narrowing or a deletion of a list sends
  nothing; copies already sent stay.
- **A followed NeoDB account's older collections arrive when they next change.**
  NeoDB's outbox serves its ten newest public posts and no more; each change to a
  collection sends an `Update` of its post.
- **A followers-only list's one-item or empty `orderedItems`** is expected to stay
  an array through Takahē's JSON-LD compaction, which declares it a list; that was
  reasoned, not run.
- **A followers-only or private list's post links to a page Mastodon's reader
  cannot open**: its `url` and the link in `content` answer 404 to anybody not
  signed in here who may read it.
- **A limited server's lists open as its posts do on its accounts' pages**: the
  Lists tab and a list's page answer whoever the list is addressed to, followed
  or not, as a limited server's posts open by direct link. The limit keeps its
  posts off the feeds and the tag pages, not off these two. A limited account is
  read the same way.
- Interoperability with a running NeoDB instance has been exercised by hand, not
  by a test suite.
