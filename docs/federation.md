# Federation

Protocols, standards and FEPs: [FEDERATION.md](../FEDERATION.md). MovieBuff's own terms live under
`https://moviebuff.social/ns#` (prefix `moviebuff`), declared in the `@context` of every note and
title document with Mastodon's `sensitive` and `Hashtag`. Below, a catalogue peer is a server whose
NodeInfo `software.name` is `moviebuff` or whose `protocols` lists `neodb`.

## Endpoints

The addresses of members, notes, titles and lists answer HTML or JSON depending on `Accept`;
`/actor` is JSON only and `/tags/` HTML only. JSON is served as `application/activity+json`; the
profiled `application/ld+json` is accepted too.

| Path | Serves |
| --- | --- |
| `/.well-known/webfinger?resource=` | JRD. Takes `acct:name@domain` or an `https` actor URL, in any case. The server's own address (`https://<domain>/`) names `/actor`. A member's links include the `http://ostatus.org/schema/1.0/subscribe` template. |
| `/authorize_interaction?uri=` | Mastodon's remote interaction, the `subscribe` template |
| `/.well-known/host-meta`, `/.well-known/host-meta.json` | The WebFinger `lrdd` template, as XRD or JSON |
| `/.well-known/nodeinfo` | Links to `/nodeinfo/2.1` and `/nodeinfo/2.0`, and to `/actor` as `https://www.w3.org/ns/activitystreams#Application`. `software.name` is `moviebuff`, `protocols` is `["activitypub", "neodb"]`. |
| `/.well-known/moviebuff` | `{"software": "moviebuff"}` |
| `/users/<name>` | `Person` with `publicKey` (`#main-key`), `endpoints.sharedInbox`, `manuallyApprovesFollowers`, `discoverable`, `indexable` and `icon`. Asked in another case, it answers `301` to the member's spelling. |
| `/users/<name>/inbox`, `/inbox` | Personal and shared inbox (POST only) |
| `/users/<name>/outbox` | `OrderedCollection`, newest first, pages of 10 (`?page=N`): public and unlisted posts, plus followers-only ones for a GET signed by an accepted follower |
| `/users/<name>/followers`, `/following` | `OrderedCollection` |
| `/users/<name>/shelf/<state>` | Title URLs on a shelf: `wishlist`, `progress`, `complete` or `dropped` |
| `/actor`, `/actor/outbox` | The instance actor, an `Application`; its outbox is always empty |
| `/notes/<uuid>` | A note, with its `/likes`, `/shares` and `/replies` beside it |
| `/activities/<uuid>` | The `Create` of a note (`410` once withdrawn), or another activity kept on its own |
| `/movies/details/<id>/` | A movie's document |
| `/tv/show/<id>/`, `/tv/show/<id>/season/<n>/`, `/tv/episode/<id>/` | A series, season or episode document |
| `/lists/<id>/`, `/lists/<id>/items` | A list's `Shelf`, and its `ShelfItem`s, 100 per page |
| `/tags/<word>` | The target of every `Hashtag` MovieBuff emits |

## An entry

An entry travels as a `Create` of a `Note`, then an `Update` once edited. A movie watched, graded
and reviewed, without `@context`, the note's `to`/`cc` and its collections:

```json
{
  "id": "https://mb.example/activities/<uuid>", "type": "Create",
  "actor": "https://mb.example/users/alice", "published": "2026-08-11T07:15:00.123456+00:00",
  "to": ["https://www.w3.org/ns/activitystreams#Public"],
  "cc": ["https://mb.example/users/alice/followers"],
  "object": {
    "id": "https://mb.example/notes/<uuid>", "type": "Note",
    "attributedTo": "https://mb.example/users/alice", "url": "https://mb.example/notes/<uuid>",
    "content": "<p>Watched <a href=\"https://mb.example/movies/details/123/\">Stalker (1979)</a> on 2026-08-10.<br>Rated 4.5/5 ⭐️⭐️⭐️⭐️½</p><p>Still the slowest hour…</p><p>#Movie #Watched #Rated</p>",
    "published": "2026-08-11T07:15:00.123456+00:00", "startTime": "2026-08-10T21:30:00+02:00",
    "movie": { "tmdb_id": 1398, "imdb_id": "tt0079944" }, "movieAction": "watched",
    "rating": 4.5, "review": "Still the slowest hour…",
    "tag": [
      { "type": "Movie", "href": "https://mb.example/movies/details/123/", "name": "Stalker (1979)" },
      { "type": "Hashtag", "name": "#Movie", "href": "https://mb.example/tags/movie" }
    ],
    "attachment": [{ "type": "Document", "mediaType": "image/jpeg", "url": "https://image.tmdb.org/…", "name": "Poster: Stalker" }],
    "relatedWith": [
      { "id": "https://mb.example/notes/<uuid>#status", "type": "Status", "status": "complete",
        "withRegardTo": "https://mb.example/movies/details/123/",
        "attributedTo": "https://mb.example/users/alice",
        "href": "https://mb.example/notes/<uuid>", "published": "2026-08-11T07:15:00.123456+00:00" },
      { "id": "…#rating", "type": "Rating", "value": 4.5, "best": 5, "worst": 0.5, "…": "…" },
      { "id": "…#comment", "type": "Comment", "content": "Still the slowest hour…", "…": "…" }
    ]
  }
}
```

| Field | Meaning |
| --- | --- |
| `tag` | One catalogue item (`Movie`, `TVShow`, `TVSeason`) whose `href` is its document here, then `Hashtag`s, then the review's `Mention`s and `Hashtag`s. An episode's note names its season. |
| `startTime` | When the viewing happened, with the UTC offset of the zone the member dated it in. A month or a year is sent as its first day. Absent when undated. |
| `startTimePrecision` | `month` or `year`; absent for a day |
| `contentMap` | The same text as `content` under one key, the review's language as a primary subtag (`fr`), only when its author gave one |
| `movie` | `tmdb_id` (int) and `imdb_id` (string), each when known |
| `movieAction` | `watched` or `watchlist`, read by older MovieBuff peers |
| `rating` | 0.5 to 5 in half steps; absent without a grade |
| `review` | Plain text; `content` carries the HTML |
| `summary`, `sensitive` | On a spoiler review: `"Spoiler: <Title> (<year>)"` (`"Spoiler: <Show> S01E09"` for TV) and `true` |
| `sensitive` alone | `true` on every entry about a sensitive title (pornography, erotica, hentai, ecchi). An entry about a title TMDB flags adult is sent unlisted, never public. |
| `relatedWith` | `Status` always, `Rating` (`best` 5, `worst` 0.5) and `Comment` when given, each with a fragment `id`, `withRegardTo`, `attributedTo`, `href`, `published`, and `updated` once edited. An episode's note carries only `Status`, for its season. |

A review or an answer written here is formatted as Mastodon formats it: links, `h-card` mentions
and `hashtag` links, each mention and hashtag also a `Mention` or `Hashtag` in `tag`. An account
this server has never seen stays text, with no `Mention`.

A movie's watchlist entry has `movieAction: "watchlist"`, `Status` `wishlist`, and no `startTime`,
`rating`, `review` or hashtags.

### TV entries

TV entries replace `movie`/`movieAction` with `watchState` (the four `Status` words) and a `tv`
object:

```json
{ "tv": { "type": "season", "tmdb_id": 95396, "season_number": 1,
          "watched": [{ "season_number": 1, "first": 3, "last": 9 }],
          "ids": { "tmdb": 95396, "tvdb": "371980" } } }
```

| Field | Meaning |
| --- | --- |
| `type` | `show`, `season` or `episode`. `tmdb_id` is always the series'; an episode adds `episode_number`. |
| `ids` | The series' ids beyond TMDB, as strings: `imdb`, `wikidata`, `tvdb`, `tvmaze`, `trakt`, `allocine`, `rottentomatoes`, `metacritic`, `mal`, `anidb`, `anilist`, `kitsu` |
| `watched` | The episodes of one sitting, or of a season or series logged in part, as runs within a season. Left off beyond 60 runs, so a missing `watched` does not mean seen whole. Never on an episode's note. |
| `stands` | On an episode's note only: the `Status` word of its season or series |
| `post` | `rating` or `review` on a note that only grades or reviews: a season or series already posted as finished, or an episode of an evening, graded in a note of its own. `Status` stays `complete`. |

Episodes watched in one evening share one note, sent again as an `Update`. A `progress` note about a
season or series gets a `Delete` when a newer viewing of it follows within the hour and reaches at
least the same readers.

## Identifying a title

Each server numbers its own catalogue, so MovieBuff never parses an id out of a foreign URL. Two
servers agree on a title through these fields, cheapest first:

| Where | Field | Example |
| --- | --- | --- |
| Movie note | `movie.tmdb_id`, `movie.imdb_id` | `1398`, `"tt0079944"` |
| TV note | `tv.tmdb_id` (series), `tv.season_number`, `tv.episode_number`, `tv.ids` | see above |
| Note | `href` of the catalogue item in `tag` (dereferenceable) | `/movies/details/123/` |
| Title document | `tmdb_id`, `imdb` | `1398`, `"tt0079944"` |
| Title document | `external_resources[].url`: the catalogues below, and peer addresses paired with it | `https://www.themoviedb.org/movie/1398` |
| Season/episode document | Its own TMDB URL, then the series' URLs, without Wikidata, and without IMDb on an episode; `partOf`; season and episode numbers in camelCase and snake_case | |

| Catalogue | Movie | Series |
| --- | --- | --- |
| TMDB | `https://www.themoviedb.org/movie/<id>` | `https://www.themoviedb.org/tv/<id>` |
| IMDb | `https://www.imdb.com/title/<tt…>/` | same |
| Wikidata | `https://www.wikidata.org/wiki/<Q…>` (`/entity/<Q…>` read too) | same |
| TheTVDB | `https://thetvdb.com/dereferrer/movie/<id>` | `https://thetvdb.com/dereferrer/series/<id>` |
| TVmaze | — | `https://www.tvmaze.com/shows/<id>` |
| Trakt | `https://trakt.tv/movies/<slug>` | `https://trakt.tv/shows/<slug>` |
| Letterboxd | `https://letterboxd.com/film/<slug>/` | — |
| Douban | `https://movie.douban.com/subject/<id>/` | — |
| Bangumi | `https://bgm.tv/subject/<id>` (`bangumi.tv` read too) | — |
| AlloCiné | `https://www.allocine.fr/film/fichefilm_gen_cfilm=<id>.html` | `https://www.allocine.fr/series/ficheserie_gen_cserie=<id>.html` |
| Rotten Tomatoes | `https://www.rottentomatoes.com/m/<slug>` | `https://www.rottentomatoes.com/tv/<slug>` |
| Metacritic | `https://www.metacritic.com/movie/<slug>` | `https://www.metacritic.com/tv/<slug>` |
| MyAnimeList, AniDB, AniList, Kitsu | `https://myanimelist.net/anime/<id>`, `https://anidb.net/anime/<id>`, `https://anilist.co/anime/<id>`, `https://kitsu.io/anime/<id>` | same |

Douban and Bangumi number a series by season, so only movies carry them. An id learned only from a
peer is used for matching, never republished.

```json
{ "id": "https://mb.example/movies/details/123/", "type": "Movie", "category": "movie",
  "url": "https://mb.example/movies/details/123/", "name": "Stalker",
  "localized_title": [{ "lang": "en", "text": "Stalker" }], "summary": "…",
  "release_date": "1979-05-13", "imdb": "tt0079944", "tmdb_id": 1398,
  "image": { "type": "Image", "url": "https://image.tmdb.org/…" },
  "cover_image_url": "https://image.tmdb.org/…",
  "external_resources": [{ "url": "https://www.themoviedb.org/movie/1398" },
                         { "url": "https://peer.example/movies/details/7/" }] }
```

`category` is `movie` or `tv`; NeoDB refuses a document without it. TV documents also carry `title`
and `brief`, and seasons `episode_count`. Movies, series and seasons name their makers in NeoDB's
`director` (a series' creators), `playwright` and `actor` (the ten leads), as lists of plain names;
episodes name nobody. A peer should fill only empty fields.

An incoming title is matched by this server's URLs, known pairings, then the fetched document;
a new title is created only once TMDB confirms its id. A document speaks only for the URL it was
fetched from, and a peer URL in it is paired only when it is on that document's own server.

When two movies turn out to be one, every note about the one that goes is rewritten in place to name
the one kept, and the rewrite is delivered to nobody; the old movie's address resolves to the kept
one. When both movies have a watchlist entry, the one on the kept movie stays and the other's note
gets a `Delete`.

## Lists

A list is a `Note` (readable `content`: name, description, link) carrying NeoDB's collection `Shelf`
in `relatedWith`:

```json
{ "relatedWith": [{
  "id": "https://mb.example/lists/12/", "type": "Shelf", "href": "https://mb.example/lists/12/",
  "name": "Movies for a rainy Sunday", "content": "Slow ones.", "mediaType": "text/plain",
  "attributedTo": "https://mb.example/users/alice",
  "published": "2026-10-17T18:02:11.123456+00:00", "updated": "2026-11-01T19:24:17.654321+00:00",
  "totalItems": 2,
  "first": "https://mb.example/lists/12/items?page=1",
  "last": "https://mb.example/lists/12/items?page=1"
}] }
```

| Field | Meaning |
| --- | --- |
| `ShelfItem` | One title: `withRegardTo` its document URL, optional `commentText`. Array order is list order. |
| `shelfType` | Never sent: NeoDB reads a `Shelf` that has one as a built-in shelf |
| `first`, `last` | The titles by reference, for public and unlisted lists |
| `orderedItems` | The titles inline, for a followers-only list while the activity stays under 40 KiB (references above) |
| `published` | The list's creation date |
| `updated` | On the `Shelf`, moves on every change; on the note, only when its text does |

A private list is never sent. A received `Shelf` without `shelfType` is kept as a list when it comes
from a catalogue peer; only its movies and whole series are kept.

## A recap of the year

A member who shares their recap posts a `Note` with their words, the recap's link and up to four
pictures. It carries `recap` (`moviebuff:recap`, `{year, href}`), which a MovieBuff peer draws as a
recap card; the pictures are `Image` attachments with alt text in `name`. Posting the recap again to
the same readers sends an `Update` of the note; to other readers, a `Delete` then a new `Create`.

## Visibility & addressing

`named` means the accounts a post mentions, and for an answer the accounts it answers.

| Visibility | `to` | `cc` |
| --- | --- | --- |
| public | `as:Public` | followers, named |
| unlisted | followers | `as:Public`, named |
| followers | followers | named |
| direct | named | — |

- A direct entry never leaves the server. An answer is never wider than the post it answers.
- A note keeps its addressing for life. A visibility change (lists included) sends a `Delete` to
  the old audience, then a `Create` at a new note id; a list's `Shelf` id, its URL, stays.
- A `Like` is addressed `to` the liked post's author only. An `Announce` is always public.
- A received post that reaches a member's inbox naming nobody counts as direct to that member.

## Verbs

| Verb | Sent | Accepted | Notes |
| --- | --- | --- | --- |
| `Create` / `Update` (Note) | yes | yes | Stored when a member follows its author, when it answers a post held here, or when it mentions a member |
| `Delete` (Note) | yes | yes | Sent with a `Tombstone`; accepted from the note's author, embedded or by id |
| `Delete` (actor) | yes | yes | See Moderation |
| `Update` (actor) | yes | yes | The whole actor document |
| `Follow` | yes | yes | Answered `Accept` (pending under `manuallyApprovesFollowers`) or `Reject`; a new follower on a catalogue peer is sent recent posts and lists |
| `Accept` / `Reject` | yes | yes | Sent with the `Follow` embedded; accepted embedded or by id. A `Reject` also ends an existing follow. |
| `Undo` | yes | yes | Of `Follow`, `Block`, `Like`, `Announce`; a `Block` must be embedded |
| `Like` | yes | yes | Kept for notes of this server |
| `Announce` | yes | yes | Kept for notes of this server, or shown as a boost from a followed account when about a title, a recap or a list |
| `Remove` | yes | yes | A title leaving a shelf: `object` the title URL, `target` `/users/<name>/shelf/<state>`; accepted for TV only |
| `Block` | yes | yes | Follows end both ways; never answered |
| `Flag` | yes | yes | See Moderation |
| anything else | — | `202`, ignored | |

Replies are ordinary `Note`s with `inReplyTo` and `Mention` tags; missing parents are fetched up to
five levels up.

The language of a received post is the first key of its `contentMap`, else `nameMap`, else
`summaryMap`, cut to the primary subtag; `@language` is not read.

A note's `likes` and `shares` carry `totalItems` (`shares` counts public boosts only); on a
public or unlisted note, `replies` names its page as `first`.

`/activities/<uuid>` serves the activity. Ids are spelled as Mastodon spells them:
`/activities/<uuid>` for a note's `Create`, `<note>#updates/<uuid>` and `<note>#delete` for its
edits and withdrawal, `<actor>#follows/<uuid>`, `#blocks/`, `#likes/`, `#undo/`, and
`#delete/<uuid>` for an erasure. A fragment id resolves to its actor or note, not to the activity.

After an `Accept` from a catalogue peer, MovieBuff reads up to 5 pages of new posts from the
followed outbox, then works back through its history, 40 pages a run, run after run. The account is
read again at most every 6 hours.

Delivery is retried with exponential backoff. As on Mastodon, a `4xx` other than `401`, `408` and
`429`, or a `501`, ends it at once. A server that failed on 7 distinct days is paused until a
delivery to it succeeds or it delivers here.

## Signatures & fetching

Incoming deliveries:

- A delivery gets `401` unsigned or failing against a key already held, `415` in another media
  type, `413` over 1 MiB, `429` past the rate limit, `403` from a suspended server or account,
  `400` when the body is not one JSON object, `404` for an unknown member; otherwise `202`.
- A key not yet held is fetched and verified before any side effect. A key that fails is fetched
  again, so the retry after a key rotation passes.
- The signature covers `digest` and `date` or `(created)`; `(request-target)` may be left out.
- `algorithm` is `rsa-sha256` or `hs2019`, both RSA with SHA-256, on RSA keys up to 4096 bits. Only
  `hs2019` may sign `(created)` and `(expires)`.
- A signature holds until `(expires)` or for five minutes, twelve hours at most, with an hour's
  leeway either side.
- `keyId` is `<actor>#main-key`, or a key document naming its owner; that owner's actor must carry
  the key. The body's `actor` must be the signer.

Outgoing POSTs are signed `rsa-sha256` over `(request-target) host date digest content-type`, keyId
`<actor>#main-key`, body `application/ld+json; profile="https://www.w3.org/ns/activitystreams"`.
GETs are signed over `(request-target) host date` by the member the fetch is for, otherwise by
`/actor`. WebFinger, NodeInfo and public list pages are fetched unsigned. Every request says
`User-Agent: MovieBuff/<version> (+https://<server>/)`.

A GET for a followers-only or direct post by anyone not allowed to read it gets `404`.

MovieBuff fetches only `https` URLs on public addresses and follows no redirect: serve each object
at its own `id`. A post whose `id` is not on its sender's host, or whose `attributedTo` is someone
else, is refused.

## Moderation on the wire

- A `Flag` is sent signed by `/actor`, with `[account, ...posts]` as `object`; `content` carries the
  reporter's text only when they chose to share it. One naming our accounts or posts is accepted at
  any inbox and never answered.
- A suspended server (subdomains included) or account: nothing is fetched from it or sent to it, and
  its follows are cut.
- A `Create` from an unfollowed account mentioning members may be held as spam; the sender is not
  told.
- A suspended member's actor (also during the 30 days before a deletion they asked for) is cut to
  `id`, `type`, `preferredUsername`, `inbox`, `outbox`, `followers`, `following` and `publicKey`,
  plus `"suspended": true` (Mastodon's `toot:suspended`). Its outbox, collections, and public or
  unlisted notes and lists answer `403`. Followers get an `Update` of the actor on suspension and on
  lift.
- An entry removed by a moderator gets a `Delete` like any withdrawal; a review removed alone is an
  `Update` of the note without it.
- On erasure, one `Delete` of the actor, with the actor id as `object`, goes out; afterwards
  WebFinger, the actor and the pages under it answer `410` to other servers until somebody takes the
  name again. A received one forgets the account and its entries.

## Known limits

- NeoDB refuses `TVEpisode`, so an episode's grade and review are lost there; NeoDB reads only the
  season's `Status` from its note.
- NeoDB keeps one mark (NeoDB's term) per season and drops it when the latest post linked to it is
  deleted.
- NeoDB treats an unlisted list (`as:Public` in `cc`) as public.
- A followers-only list over 40 KiB reaches NeoDB without its titles: NeoDB fetches pages as its
  instance actor, which follows nobody.
- Public list pages are read unsigned, so a collection closed to anonymous reads arrives without its
  titles.
- Takahē/NeoDB lowercase `to` before matching followers: followers-only posts by a username with
  capitals are visible only to their owner there.
- Withdrawals reach followers, accounts that reacted and the accounts a post mentions. Servers that
  got a copy any other way keep it.
- NeoDB's outbox serves its 10 newest posts. A followed account's older collections arrive when they
  next change.
- Catalogue entries about books, music or games are dropped.
- A movie a peer sends as `dropped` is shown as given up on its post but filed on no shelf: movies
  cannot be dropped here.
- The parent of an answer is fetched as the instance actor, so followers-only parents are not read.
- An account whose WebFinger domain differs from its actor's host is never linked in a mention, and
  is looked up again at most once a day.
