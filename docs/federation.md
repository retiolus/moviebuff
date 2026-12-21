# Federation

## Overview

An entry (a viewing, a grade, a review, a watchlist entry, a series' standing) travels as a
`Create` of a `Note` (`Update` once edited). `content` is a readable sentence, so any Fediverse
server (Mastodon, Pixelfed, Misskey, Bookwyrm…) shows it as a post: one paragraph for the sentence
and its grade, the review's own paragraphs, one for the hashtags. Catalogue servers read the rest:
the title in `tag` and the entry in `relatedWith`, in NeoDB's vocabulary (`Status`, `Rating`,
`Comment`, `Shelf`). MovieBuff adds no activity type. Its own terms live in
`https://moviebuff.social/ns#` and are declared in every `@context`, with Mastodon's `sensitive` and
`Hashtag`.

Protocols, standards and FEPs: [FEDERATION.md](../FEDERATION.md).

## Endpoints

Every path answers HTML or JSON depending on `Accept`. JSON is served as
`application/activity+json`, and the profiled `application/ld+json` is accepted as well.

| Path | Serves |
| --- | --- |
| `/.well-known/webfinger?resource=` | JRD (`application/jrd+json`). Takes `acct:name@domain` or an `https` actor URL, in any case, and answers in the member's own spelling. The server's own address (`https://<domain>/`) names `/actor` (FEP-d556). Every member who posts to the Fediverse is found, whether or not they show in searches and directories (`discoverable`); a member's links include the `http://ostatus.org/schema/1.0/subscribe` template. CORS open, a 404 included. |
| `/authorize_interaction?uri=` | Mastodon's remote interaction, named in WebFinger as the `http://ostatus.org/schema/1.0/subscribe` template. Takes `acct:name@host`, `name@host` or an `https` address, and sends the member, signed in first, to the page here of that account or post, to follow or answer it. A post not held is read from its server as `/actor` and kept. |
| `/users/<name>/remote-follow?server=` | A visitor's Follow on a profile, sent to their server's follow page with the actor's address: `ostatus_subscribe?acct=` for Pleroma, Akkoma and BookWyrm, `authorize-follow?acct=` for Misskey and its forks, `search?q=@name@host` for NeoDB, which names no follow page, `authorize_interaction?uri=` for Mastodon, MovieBuff and any server never met here. The software is what this server already knows of it, otherwise read from its NodeInfo at that moment: only when our own page sent the request (`Sec-Fetch-Site`), on that host alone, about 3 s per hop, kept a day, at most 5 servers a minute per visitor and 20 in all, and never written down; unread, it is taken for Mastodon. Our own server sends them to sign in; a server suspended here, or a name that is not a public host, brings them back to the profile. `robots.txt` keeps crawlers off it. |
| `/.well-known/host-meta`, `/.well-known/host-meta.json` | The WebFinger address as an `lrdd` template (RFC 6415): XRD (`application/xrd+xml`), or JSON at `.json` and when `Accept` prefers it. CORS open. |
| `/.well-known/nodeinfo` | Links to `/nodeinfo/2.1` and `/nodeinfo/2.0`, and to `/actor` as `https://www.w3.org/ns/activitystreams#Application` (FEP-2677). `software.name` is `moviebuff`, `protocols` is `["activitypub", "neodb"]`. `usage.users.total` counts active accounts that are neither suspended nor awaiting erasure; `activeMonth` and `activeHalfyear` count those who used the site signed in within 30 and 180 days, noted once a day as Mastodon does; `localPosts` counts their standing posts, edited ones included and those kept to their author aside. CORS open. |
| `/.well-known/moviebuff` | `{"software": "moviebuff"}` |
| `/users/<name>` | `Person` with `publicKey` (`#main-key`), `endpoints.sharedInbox`, `manuallyApprovesFollowers`, `discoverable`, `indexable`, and an `icon`: the member's picture, or for a member who chose none the MovieBuff mark, a 400×400 PNG at `/static/img/avatar-default.png` whose address does not change. Asked in another case, it and the pages under it answer `301` to the member's spelling; the inbox takes a delivery in any case, where it was sent. |
| `/users/<name>/inbox`, `/inbox` | Personal and shared inbox (POST only) |
| `/users/<name>/outbox` | `OrderedCollection`, newest first, pages of 10 (`?page=N`). Lists public and unlisted posts, plus followers-only ones when the GET is signed by an accepted follower. |
| `/users/<name>/followers`, `/following` | `OrderedCollection` |
| `/users/<name>/shelf/<state>` | Current standing as an unpaginated `OrderedCollection` of title URLs. `<state>` is `wishlist`, `progress`, `complete` or `dropped`. |
| `/actor`, `/actor/outbox` | The instance actor: an `Application` named after the domain (`acct:<domain>@<domain>`). WebFinger links it as `self` and as `https://www.w3.org/ns/activitystreams#Service`. Its outbox is always empty. JSON only. |
| `/notes/<uuid>` | A note, standalone with its own `@context`. Its `/likes`, `/shares` and `/replies` collections sit beside it; `/replies?page=1` is the page its `replies` names as `first`. |
| `/activities/<uuid>` | The `Create` that carried a note, serving the note as it stands; `410` once withdrawn. Also every activity kept on its own: a `Delete` written as one, an `Announce`, a `Remove`, an `Accept` or `Reject`, an actor's `Update`. |
| `/movies/details/<id>/` | A movie's catalogue document |
| `/tv/show/<id>/`, `/tv/show/<id>/season/<n>/`, `/tv/episode/<id>/` | A series, season or episode document |
| `/lists/<id>/`, `/lists/<id>/items` | A list's `Shelf`, and its titles: 100 `ShelfItem`s per page (`?page=N`) |
| `/tags/<word>` | HTML only: the target of every `Hashtag` MovieBuff emits |

## An entry

A movie watched, graded and reviewed. The `@context` and the note's `to`/`cc` (a copy of the
activity's) are trimmed:

```json
{
  "id": "https://mb.example/activities/<uuid>",
  "type": "Create",
  "actor": "https://mb.example/users/alice",
  "to": ["https://www.w3.org/ns/activitystreams#Public"],
  "cc": ["https://mb.example/users/alice/followers"],
  "published": "2026-08-11T09:15:00+02:00",
  "object": {
    "id": "https://mb.example/notes/<uuid>",
    "type": "Note",
    "attributedTo": "https://mb.example/users/alice",
    "url": "https://mb.example/notes/<uuid>",
    "content": "<p>Watched <a href=\"https://mb.example/movies/details/123/\">Stalker (1979)</a> on 2026-08-10.<br>Rated 4.5/5 ⭐️⭐️⭐️⭐️½</p><p>Still the slowest hour…</p><p>#Movie #Watched #Rated</p>",
    "published": "2026-08-11T09:15:00+02:00",
    "startTime": "2026-08-10T21:30:00+02:00",
    "movie": { "tmdb_id": 1398, "imdb_id": "tt0079944" },
    "movieAction": "watched",
    "rating": 4.5,
    "review": "Still the slowest hour…",
    "tag": [
      { "type": "Movie", "href": "https://mb.example/movies/details/123/", "name": "Stalker (1979)" },
      { "type": "Hashtag", "name": "#Movie", "href": "https://mb.example/tags/movie" }
    ],
    "attachment": [{ "type": "Document", "mediaType": "image/jpeg", "url": "https://image.tmdb.org/…", "name": "Poster: Stalker" }],
    "likes":   { "id": "https://mb.example/notes/<uuid>/likes",   "type": "Collection", "totalItems": 0 },
    "shares":  { "id": "https://mb.example/notes/<uuid>/shares",  "type": "Collection", "totalItems": 0 },
    "replies": { "id": "https://mb.example/notes/<uuid>/replies", "type": "Collection",
                 "first": "https://mb.example/notes/<uuid>/replies?page=1" },
    "relatedWith": [
      { "id": "https://mb.example/notes/<uuid>#status", "type": "Status", "status": "complete",
        "withRegardTo": "https://mb.example/movies/details/123/",
        "attributedTo": "https://mb.example/users/alice",
        "href": "https://mb.example/notes/<uuid>", "published": "2026-08-11T09:15:00+02:00" },
      { "id": "…#rating", "type": "Rating", "value": 4.5, "best": 5, "worst": 0.5, "…": "…" },
      { "id": "…#comment", "type": "Comment", "content": "Still the slowest hour…", "…": "…" }
    ]
  }
}
```

| Field | Meaning |
| --- | --- |
| `tag` | Exactly one catalogue item (`Movie`, `TVShow`, `TVSeason`) with `href` pointing at its document here, then `Hashtag`s (`#Movie`/`#TV`, `#Watched`, `#Rated`), then the `Mention`s and `Hashtag`s of the review (see below). An episode's note names its season: a catalogue files no episode, and the `tv` object still says which episode it was. |
| `startTime` | When the viewing happened, with the UTC offset of the zone the member dated it in: its date is the member's day. A month or a year is sent as its first day. Absent when undated. |
| `startTimePrecision` | `month` or `year` when `startTime` stands for no more than that; absent for a day. Read first; a note without it is read from an English `content` ("in March 2015", "in 2015"), so a MovieBuff that predates the field reads a translated note's month or year as its first day. |
| `contentMap` | `{"<language>": <content>}`, one key, the same text as `content`, only when the entry has a review whose author said its language. The key is the bare primary subtag (`fr`, not `fr-FR`). The sentence before the review is then written in that language when this server is translated into it ("Vu … en mars 2015."), in English otherwise; without a review, it is always English. |
| `movie` | `tmdb_id` (int) and `imdb_id` (string), each sent when known. Movies only. |
| `movieAction` | `watched` or `watchlist`. Movies only. Older MovieBuff peers read this field. |
| `rating` | 0.5 to 5 in half steps. Absent when no grade was given. |
| `review` | Plain text: at most 2,000 characters written here, up to 10,000 brought by an import; up to 10,000 kept from a peer. `content` carries the HTML. |
| `summary`, `sensitive` | Only on a review its author marked as a spoiler: `"Spoiler: <Title> (<year>)"` for a movie, `"Spoiler: <Show> S01E09"` for TV (see below), in the review's language like the sentence, and `true`. The `summary` of a received entry is kept as its warning and folds its review on the title's page. |
| `sensitive`, sensitive title | Also `true`, with no `summary` of its own, on every entry about a sensitive title (pornography, erotica, hentai, ecchi), so the poster is hidden. An entry about a title TMDB flags adult never goes out public: a public one is sent unlisted, as for a limited member. |
| `relatedWith` | NeoDB pieces. `Status` is always present (`wishlist`, `progress`, `complete`, `dropped`). `Rating` (`best` 5, `worst` 0.5) and `Comment` appear only when given. On an episode's note, only `Status`, saying where its season stands (`tv.stands`): `progress` from the first episode, `complete` once every episode is logged. Each piece has an `id` (a fragment of the note), `withRegardTo`, `attributedTo`, `href`, `published`, and `updated` once edited. |

### Words written here

A review or an answer written here is marked up as Mastodon marks it up, paragraphs at blank
lines and `<br>` at line breaks:

| Typed | `content` | `tag` |
| --- | --- | --- |
| `https://…` | `<a href="…" target="_blank" rel="nofollow noopener" translate="no">`, with Mastodon's `invisible` and `ellipsis` spans hiding the scheme, `www.` and all past 30 characters | — |
| `@name` (a member here), `@name@server` (an account this server already holds) | `<span class="h-card" translate="no"><a href="<actor url>" class="u-url mention">@<span>name</span></a></span>` | `{"type": "Mention", "href": <actor id>, "name": "@name@server"}` |
| `#word` (holding a letter, after a space) | `<a href="https://<server>/tags/word" class="mention hashtag" rel="tag">#word</a>` | `{"type": "Hashtag", "name": "#word", "href": …}`, once per word with the entry's own |

An account this server has never seen stays text: the post is sent at once, and the account is
looked up by WebFinger afterwards, so the next mention of it links. Past 20 accounts or 20 hashtags, a
new one stays text, which keeps a note with the entry's own three under the 32 Misskey files. Words brought by an import (until
their author saves them here), an entry kept to its author, and an entry of a member whose federation is off name nobody. Nobody is
named who blocks the author or is blocked by them; a limited member names only their followers, as
Mastodon addresses a silenced account. Here, a review's names open the accounts' pages only when its
note declares them, and a post or a review from elsewhere has its mentions and hashtags opened here. `review` and the NeoDB `Comment` keep the typed text.

### Rewatches and the watchlist

A viewing that is not the member's first of the title, movie or TV, opens its `content` on
`Rewatched` instead of `Watched` ("Rewatched S01E01–E03 of …" for part of a season); every field is
a viewing's as usual, so a reader that ignores the sentence files it as one.

A movie's watchlist entry has `movieAction: "watchlist"`, `Status` `wishlist`, and no
`startTime`, `rating`, `review` or hashtags.

### TV entries

TV entries replace `movie`/`movieAction` with `watchState` (the four `Status` words) and a `tv`
object:

```json
"tv": { "type": "season", "tmdb_id": 95396, "season_number": 1,
        "watched": [{ "season_number": 1, "first": 3, "last": 9 }],
        "ids": { "tmdb": 95396, "tvdb": "371980" } }
```

- `type` is `show`, `season` or `episode`; `tmdb_id` is always the series'; an episode adds
  `episode_number`. `ids` (string values) appears only when the series has ids beyond TMDB: `imdb`,
  `wikidata`, `tvdb`, `tvmaze`, `trakt`, `allocine`, `rottentomatoes`, `metacritic`, `mal`, `anidb`,
  `anilist`, `kitsu`.
- `watched` lists the episodes covered by one sitting, as runs within a season, at most 60 runs
  (omitted beyond that). A season or series logged with only some of its episodes ticked carries
  them too; one seen whole does not. Never present on an episode's own note.
- `stands` appears on an episode's note only: the `Status` word of its season or series.
- `post` is `rating` or `review` on a season's or series' note for a grade or words given to it
  after its finish was already told (an earlier note said `complete` to the same readers), and on
  an episode's own note for a grade or words given to an episode watched in an evening: the
  episode stays in the evening's note, and its grade is a note of its own beside it, dated as the
  episode and sent only if the evening was, unless it carries words. Everything else is unchanged: `watchState` and `Status` stay `complete`, `Rating`
  and `Comment` as usual, so a reader that ignores `post` files it as before. `content` opens on
  `Rated <title> 3.5/5` or `Reviewed <title>`, without `#Watched`. A reader that knows `post`
  shows the note as a rating or a review rather than as a second finish.
- A review marked as a spoiler adds `summary: "Spoiler: <Show> S01E09"` and `sensitive: true`, named
  by number, never by the episode's title.
- A sitting that grows during an evening is one note, rewritten with `Update`.
- A `progress` note about a season or series published less than an hour before a newer viewing
  of it is withdrawn with a `Delete` when that viewing is delivered to at least the same readers.

## Identifying a title

Each server numbers its own catalogue, so MovieBuff never parses an id out of a foreign URL. Two
servers agree on a title through these fields, cheapest first:

| Where | Field | Example |
| --- | --- | --- |
| Movie note | `movie.tmdb_id`, `movie.imdb_id` | `1398`, `"tt0079944"` |
| TV note | `tv.tmdb_id` (series), `tv.season_number`, `tv.episode_number`, `tv.ids` | see above |
| Note | `href` of the catalogue item in `tag` (dereferenceable) | `/movies/details/123/` |
| Title document | `tmdb_id`, `imdb` | `1398`, `"tt0079944"` |
| Title document | `external_resources[].url`: every catalogue below the title is known at, and every peer address already paired with the title | `https://www.themoviedb.org/movie/1398` |
| Season/episode document | Its own TMDB season/episode URL first, then the series' URLs (no Wikidata URL on either, no IMDb URL on an episode). `partOf`, plus `seasonNumber`/`season_number` and `episodeNumber`/`episode_number` in both spellings. | |

The catalogue addresses written into `external_resources`, and read back out of a peer's:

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

Douban and Bangumi number a series by season, so a series carries neither. The other identifiers
read from Wikidata (some hundred on a well-known movie) are kept to recognise a title by and are never
published. Neither is an identifier only a peer gave: it is read and believed, never passed on. When a
title holds two values at one catalogue, the one from the better source is published (by hand, then
TMDB, then the anime correspondence tables, then Wikidata).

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

`category` is `movie` or `tv`. NeoDB refuses a document without it. TV documents also carry `title`
and `brief`, and seasons carry `episode_count`.

Movies, series and seasons also name who made them, in NeoDB's `director`, `playwright` and `actor`:
lists of plain names, never objects. `director` holds the directors (a series: its creators, or else
its most frequent directors), `playwright` the screenplay, writer, teleplay and story credits, and
`actor` the ten leads in billing order. Episodes name nobody. A peer should fill only empty fields.

MovieBuff resolves an incoming title by its own URLs, then known pairings, then the fetched
document. A document speaks only for the URL it was fetched from, a peer URL in it is paired only
when on that document's own server, and a new title is created only once TMDB confirms its id.

## Lists

A list is a `Note` (readable `content`: name, description, link) carrying NeoDB's collection `Shelf`
in `relatedWith`:

```json
"relatedWith": [{
  "id": "https://mb.example/lists/12/", "type": "Shelf", "href": "https://mb.example/lists/12/",
  "name": "Movies for a rainy Sunday", "content": "Slow ones.", "mediaType": "text/plain",
  "attributedTo": "https://mb.example/users/alice",
  "published": "2026-10-17T18:02:11.123456+00:00", "updated": "2026-11-01T19:24:17.654321+00:00",
  "totalItems": 2,
  "first": "https://mb.example/lists/12/items?page=1", "last": "https://mb.example/lists/12/items?page=1"
}]
```

- Each title is `{"type": "ShelfItem", "withRegardTo": "<title document URL>", "commentText": "…"}`.
  `commentText` is optional, and array order is list order.
- A list is never sent with `shelfType`: NeoDB reads a `Shelf` that has one as a member's built-in
  shelf.
- Public and unlisted lists name their titles by reference (`first`/`last`), served unsigned. A
  followers-only list inlines them as `orderedItems` while the activity stays under 40 KiB, and
  falls back to references above that.
- `published` is the list's creation date everywhere. The `Shelf`'s `updated` moves forward on every
  change. The note's `updated` changes only when its text does.
- Changes are batched into one `Update` about a minute after the last one.
- A change of audience sends a `Delete` of the note, then a `Create` at a new note id (the list URL
  stays). A private list is never sent.
- Incoming: a note carrying a `Shelf` without `shelfType` is kept as a list when it comes from a
  MovieBuff server or one whose NodeInfo advertises `neodb`. Only its movies and whole series are
  kept.

## A recap of the year

A member who shares their recap posts a `Note`: their own words, then the recap's link on a line of
its own, in the visibility they pick, with up to four pictures they tick: the recap's stories
(1080×1920) and its link picture (1200×630). The recap page itself is HTML only, sent with
`X-Robots-Tag: noindex, noarchive`.

```json
"content": "<p>My 2025 in movies and series</p><p><a href=\"https://mb.example/recap/<key>/\">…</a></p>",
"recap": { "year": 2025, "href": "https://mb.example/recap/<key>/" },
"attachment": [
  { "type": "Image", "mediaType": "image/png", "width": 1080, "height": 1920,
    "url": "https://mb.example/recap/<key>/stories/summary.png",
    "name": "The year 2025 of @alice on MovieBuff: 72 movies, 111 episodes, 220 hours watched." }
]
```

| Field | Meaning |
| --- | --- |
| `recap` | `moviebuff:recap`: the year and the recap's page. A MovieBuff peer draws the post as a recap card, the words above it and the line linking `href` left to the card; elsewhere it is unknown and ignored. Kept only when `href` is an `https` address on the note's own host and `year` a whole number. |
| `attachment` | One `Image` per picture, its description in `name` (as Mastodon reads it), in the language the member posted in. Served at `/recap/<key>/card.png` and `/recap/<key>/stories/<moment>.png` to anyone, `noindex`, with `Last-Modified` and `Cache-Control: no-cache`. When the recap is made again they show its new drawing, and answer nothing until it is drawn; a recap made to count more moves to a new link, and the old pictures stop answering, as they do once the link is taken back or the member's account is hidden. Each address ends in `?v=` and the time it was drawn, so a peer keeping pictures by address fetches a new drawing. A card draws the first four `https` pictures served from the note's own host. |

Without a picture, the post carries no `attachment`, and the link's OpenGraph preview (`og:image`,
1200×630 PNG with `og:image:alt`) is what Mastodon draws under it; with one, Mastodon draws the
pictures and no preview.

A member posts one recap of a year at a time. Posting it again to the same readers sends an `Update`
of the standing note (same `id` and `published`, a new `updated`, id `<note>#updates/<uuid>`), which
Mastodon shows as an edit; to other readers, the standing note gets its `Delete` and a new `Create`
follows. Taking the recap's link back sends the note's `Delete`.

## Visibility & addressing

MovieBuff uses Mastodon's four visibilities. `named` means the accounts a post mentions, and for an
answer the accounts it answers.

| Visibility | `to` | `cc` |
| --- | --- | --- |
| public | `as:Public` | followers, named |
| unlisted | followers | `as:Public`, named |
| followers | followers | named |
| direct | named | — |

- A direct entry never leaves the server and names nobody. An answer is never wider than the post
  it answers.
- A post is sent to each account it mentions that its followers' delivery does not reach. An edit
  goes to the accounts it mentions and those it mentioned before; one mentioned anew also gets it
  as a `Create`. A `Delete` goes to them too, once to an account that also reacted. A member
  here who is mentioned is notified; an edit rewrites the line's words without ringing, and takes
  the line back from a member it stops mentioning.
- A note keeps its addressing for life. A visibility change sends a `Delete` to the old audience,
  then a `Create` at a new id. A `Delete` or `Remove` is addressed like the post it withdraws.
- A `Like` is addressed `to` the liked post's author only. An `Announce` is always public.
- A reader who never received a note gets it as a `Create` without `updated`, even when it has been
  edited.
- Incoming addressing is read from the activity and its note together. A post that reaches a
  member's inbox naming nobody counts as direct to that member.

## Verbs

| Verb | Sent | Accepted | Notes |
| --- | --- | --- | --- |
| `Create` / `Update` (Note) | yes | yes | Stored when a member follows the author, when it answers a post held here, or when it mentions a member (mentions are screened for spam). A member it mentions and addresses is notified, an answer included; one it answers is told once. |
| `Delete` (Note) | yes | yes | Sent with a `Tombstone` object, as Mastodon does. Accepted from the note's author, followed or not. Embedded object or bare id. Addressed to the public alone at the shared inbox, it is taken in when this server holds a copy of a note from the author's own server. |
| `Delete` (actor) | yes | yes | Sent on account erasure, see Moderation, with the actor id as `object`. Accepted: the account, its entries, its follows both ways and its held mentions are forgotten. Addressed to the public alone at the shared inbox, it is taken in when this server holds the account's key. |
| `Update` (actor) | yes | yes | Sends the whole actor document. |
| `Follow` | yes | yes | Answered with `Accept`. Stays pending without an answer when `manuallyApprovesFollowers` is set. Answered with `Reject` when the target is not ours, is blocked or is suspended. A new follower on a MovieBuff or NeoDB server is sent the member's recent posts and lists that server does not already hold; a `Follow` repeated by an accepted follower is answered with `Accept` alone. |
| `Accept` / `Reject` | yes | yes | Sent with the whole `Follow` embedded. Accepted when the object is our `Follow`, embedded or by its id; one naming a `Like` or a reply settles nothing. A `Reject` also ends an existing follow. Once a follow is accepted, MovieBuff reads the followed outbox once (see below). |
| `Undo` | yes | yes | Of `Follow`, `Block`, `Like`, `Announce`. Undoing a `Block` requires the embedded object. A `Follow`, `Like` or `Announce` may be named by bare id. |
| `Like` | yes | yes | Kept for notes of this server and served in `/likes`. |
| `Announce` | yes | yes | Kept for notes of this server (served in `/shares`, public boosts only), or shown as a boost when it comes from a followed account and the note names a movie or series, shares a recap or carries a list. |
| `Remove` | yes | yes | A title leaving a shelf: `object` is the title URL, `target` is `/users/<name>/shelf/<state>`. Sent once, only for an entry whose post still stands, and for a viewing only when no other viewing of the title is left. Accepted for TV entries only. Also sent when a viewing takes a title off the watchlist, unless the viewing's delivered note names that title: so for the series when an episode is seen. |
| `Block` | yes | yes | Sent with id `<actor>#blocks/<uuid>`. Follows end both ways. Never answered. Undoing it does not restore follows. |
| `Flag` | yes | yes | See Moderation. |
| anything else | — | `202`, ignored | |

### Replies

Replies are ordinary `Note`s with `inReplyTo` and `Mention` tags, and a `contentMap` when their
author said their language. When a post is opened, its `replies` collections are walked out of band.
Missing parents are fetched up to five levels up.

### Language

The language of a received entry or reply is the first key of its `contentMap`, else `nameMap`, else
`summaryMap`, cut to the primary subtag (`fr-CA` is `fr`); `und` or no map is no language.
`@language` in the context is not read, as Mastodon and NeoDB do not read it.

### Collections of a note

`likes` and `shares` carry `totalItems`, reactions from here and from
elsewhere, counted when the note is served (as a document, in the outbox, by its activity, in an
`Update`, or sent to a follower for the first time); a new note says `0`. `shares` counts public
boosts only. A public or unlisted note's `replies` names its one page as `first`, by address, so a
copy kept elsewhere still leads to the open answers as they stand. A note for fewer gives the
collection's `id` alone: it is read signed by an account allowed to read the note. The collection
itself lists its answers inline too.

### Activity ids

Activity ids answer when dereferenced, spelled as Mastodon spells them. A note's `Create` keeps
`/activities/<uuid>` for the note's life; its edits are `<note>#updates/<uuid>` and its withdrawal
`<note>#delete`. A reader who never received the note gets it as a `Create` under the original id.
`Follow`, `Block` and `Like` are `<actor>#follows/<uuid>`, `<actor>#blocks/<uuid>` and
`<actor>#likes/<uuid>`; the `Undo` of one is `<actor>#undo/<uuid>`, the same on every send of it.
An account's erasure is `<actor>#delete/<uuid>`. A fragment resolves to its actor or note. Follows
and blocks made earlier keep the ids they were sent with.

### Outbox reading

After an `Accept`, MovieBuff reads the followed account's outbox once, then at
most every 6 hours. It reads only servers whose NodeInfo says `moviebuff` or lists `neodb`, at most
3 pages, 60 items and 1 MiB per page. Items whose id is not on the actor's host are dropped.

### Delivery

A worker sends activities with exponential backoff and bounded retries. As on
Mastodon, a `4xx` other than `401`, `408` and `429`, or a `501`, ends a delivery at once, and so
does such an answer to reading the recipient's actor, or an actor that is refused, not an actor or
too large; anything else, a host held back included, is retried. Deliveries to a
server pause once it has failed on 7 distinct days, and resume after a success or a verified
incoming delivery. No answer, a `5xx` other than `501`, `401`, `408` and `429` count as failures.

## Signatures & fetching

### Incoming deliveries

- At the door: `401` without a `Signature` `keyId` (an RFC 9421-only sender falls back to
  draft-cavage), `415` for another media type, `413` when `Content-Length` says over 1 MiB, `429`
  past the rate limit, `403` from a suspended server or account, `400` for a body that is not one
  JSON object in UTF-8; `401` when the signer's key is already held and the signature, its digest
  or its time fail, nothing kept (a key that no longer verifies is read again for the next try);
  otherwise `202`.
- A signature from a key not held yet is verified after the `202` and before any side effect; a
  delivery that fails verification is dropped, its body with it. When the signer's actor cannot be
  read for now (no answer, a `5xx` other than `501`, `401`, `408`, `429`), the key last read from
  them is used. With no key held, when their server does not answer or answers `429` or `502` and above, the delivery
  is tried again for about an hour if that server delivered here before, and the server is not
  asked again for a few minutes.
- As on Mastodon, the signature must cover `digest` and `date` or `(created)`; `(request-target)`
  may be left out. `algorithm` is `rsa-sha256` or `hs2019` (the default), both read as RSA with
  SHA-256, and only `hs2019` may sign `(created)` and `(expires)`. `Digest` may list several
  digests, one of them `SHA-256`. A signature lasts until `(expires)` or for five minutes, twelve
  hours at most, with an hour's leeway either side; signed GETs are timed the same way. Only RSA
  keys up to 4096 bits are accepted. The body's `actor` must be the signer.
- `keyId` is either `<actor>#main-key` or a separate key document naming its owner (GoToSocial
  style). In the second case the owner's actor document must carry the same key.

### Outgoing requests

- POSTs are signed `rsa-sha256` over `(request-target) host date digest content-type` with keyId
  `<actor>#main-key`, the body sent as
  `application/ld+json; profile="https://www.w3.org/ns/activitystreams"`.
- GETs are signed over `(request-target) host date`, query included, by the member the fetch is for,
  otherwise by `/actor`. After a `401`, the GET is retried signed over the path alone.
- WebFinger, NodeInfo and public list pages are fetched unsigned.
- Every request says `User-Agent: MovieBuff/<version> (+https://<server>/)`.

### Signed GETs to MovieBuff (authorized fetch)

- A non-public post is served only to a GET signed by an accepted follower or an account it names
  (their own key: an instance actor follows nobody); anyone else gets `404`.
- Signatures are checked only against keys already held, learned from a verified delivery or a
  fetched actor document. An unknown key reads as unsigned.
- A signer blocked by or blocking the author, or a suspended one, gets refused, and sees empty
  collections.
- An answer read for one signer says `Cache-Control: private, no-store`; signed reads are
  rate-limited per IP (`429` with `Retry-After`).
- Anything read for nobody in particular (what is open, an actor, a title, a collection read
  unsigned, WebFinger, NodeInfo) says `Cache-Control: public, max-age=60, stale-while-revalidate=60`,
  so a reverse proxy can answer the servers a boost brings from one copy. The shipped nginx site
  never keeps an outbox. A post deleted or narrowed can be served from it for two minutes, and an
  open post to a refused signer, as an unsigned read always could.

### What MovieBuff refuses to fetch

- Any URL taken from a payload that is not `https`, or that resolves to a non-global address.
  Redirects are not followed, responses are size-capped, and each request has a 25 s deadline.
- A post whose `id` is not on its sender's host, or whose `attributedTo` is someone else, is
  refused.

## Moderation on the wire

- A `Flag` is sent signed by `/actor`, with `[account, ...posts]` as `object`. `content` carries the
  reporter's text only when they chose to share it. No category or rules.
- A `Flag` is accepted at any inbox when it names one of our accounts or posts, or an answer to one.
  It goes to the moderators' queue and is never answered.
- A suspended server (subdomains included) or account gets `403` on its POSTs; nothing is fetched
  from it or sent to it, and follows are cut. A limited one needs manual approval for its follows,
  and its posts reach only members following the account. Neither list appears in NodeInfo.
- A suspended member, or one in the 30 days before a self-requested deletion, has their actor
  document cut to `id`, `type`, `preferredUsername`, `inbox`, `outbox`, `followers`, `following`
  and `publicKey`, plus `"suspended": true` (Mastodon's `toot:suspended`). Their outbox,
  collections, shelves, and public or unlisted notes and lists answer `403`, as on Mastodon; the
  rest answers `404`. Followers receive an `Update` of the actor on
  suspension and on lift. While suspended, only withdrawals and `Reject`s go out.
- A limited member's public posts go out unlisted.
- When a moderator removes a member's entry, a whole post gets a `Delete` like any withdrawal and
  the entry stays here, its next note at a new address; a review removed alone is an `Update` of
  the note without it.
- On erasure, a single `Delete` of the actor goes to every follower inbox, every inbox the member
  wrote to directly, and every account that reacted to their posts. It is signed before the key is
  destroyed, so it is abandoned if not delivered within an hour. Afterwards WebFinger, the actor
  and the pages under it answer `410` to other servers, until somebody takes the name again.
- A `Create` from an unfollowed account mentioning members may be held as spam,
  for example for many mentions, listed words, or links from a new account. The sender is not told.
  Posts removed by moderators stay hidden, and their server is not told either.

## Merged movies

When two movies turn out to be one, every note a member wrote about the one that goes is rewritten
in place to name the one kept: the same note `id`, stored as an `Update` with a new `updated`, and
delivered to nobody. A peer reading the note again sees the movie kept; the old movie's address
still resolves to it. A watchlist line on both movies keeps the one on the movie kept, and the other
note gets a `Delete`.

## Known limits

- NeoDB refuses `TVEpisode`, so an episode's grade and review are lost there; its note reaches NeoDB as where its season stands.
- NeoDB keeps one mark per season and drops it when the latest post linked to it is deleted: taking back the newest episode removes the season's mark there until the next episode is logged. Editing an older episode's note re-dates the mark to that note's `published`.
- Only movies and series are kept: catalogue entries about books, music or games are dropped.
- A movie a peer marks `dropped` is shown as given up on its post but filed on no shelf: movies cannot be dropped here.
- NeoDB treats an unlisted list (`as:Public` in `cc`) as public.
- A followers-only list over 40 KiB reaches NeoDB without its titles (NeoDB fetches pages as its
  instance actor, which follows nobody). A NeoDB collection closed to anonymous reads is shown here
  without its titles.
- After a partial read, NeoDB retries with the titles it was first sent. A followers-only list
  changed in the meantime can revert there until its next change.
- Takahē/NeoDB lowercase `to` before matching followers. Followers-only posts by a username with
  capitals are visible only to their owner there.
- Withdrawals reach followers, reactors and the accounts a post mentions; the erasure `Delete`
  reaches followers and reactors. Servers that got a copy any other way keep it.
- NeoDB's outbox serves its 10 newest posts. A followed account's older collections arrive when they
  next change.
- A list can be shared with accounts on this server only, not with named remote accounts.
- The parent of an answer is fetched as the instance actor, so followers-only parents are not read.
- NeoDB interoperability has been tested by hand, not by a test suite.
- A mention of an account this server has never seen is sent as text: only a later post links it.
- An account whose WebFinger domain differs from its actor's host never links, and is looked up
  again at most once a day, as is a name that does not answer.
- An account a later edit stops mentioning gets neither the following edits nor the `Delete`,
  unless it follows the author; Mastodon keeps sending to it.
