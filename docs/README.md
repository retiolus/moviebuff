# MovieBuff ActivityPub extensions

MovieBuff extends ActivityStreams objects with a `movie` property when
publishing notes related to a movie. This is permitted by ActivityStreams 2.0
Core (§5 *Extensibility*), which allows additional, non-standard properties.

```json
{
  "type": "Note",
  "movie": {
    "tmdb_id": 123,
    "imdb_id": "tt1234567"
  }
}
```

Both identifiers are optional and included only when available. This structure
is specific to MovieBuff and is not part of the standard ActivityStreams
vocabulary.

A remote activity is stored as it arrives; the `movie` extension is read later,
when a stored note is first rendered — on a timeline, a remote profile, or a
note page. At that point `fedi.utils.ensure_movie` creates or looks up the
matching record from `tmdb_id` or `imdb_id`.

Metadata is completed from the TMDb API **only when a `tmdb_id` is present**. A
note that carries `imdb_id` alone yields a `Movie` with an empty `title`,
`overview` and poster, because TMDb is queried by its own identifier. Send
`tmdb_id` whenever you have it.

MovieBuff may also include non-standard top-level `rating` and `review`
properties on `Note` objects. These extensions are permitted by
ActivityStreams 2.0 Core §5 (*Extensibility*).

- `rating` — a number from `0.5` to `5.0` in half-point steps, sent raw
  (`4.5`, not `"4.5"`), omitted when the member did not rate.
- `review` — plain text, at most 500 characters, omitted when empty. It is not
  HTML; the `content` of the same note carries the rendered version.

Both appear only on the note for a viewing. A note announcing a watchlist
addition never carries them.

## `relatedWith` — the mark itself

`rating` and `review` above are MovieBuff's own spelling, read by MovieBuff
peers. A catalogue server reads the same mark from `relatedWith`, a list of
pieces beside the `tag` that names the work. This vocabulary is not ours: it is
NeoDB's, reused rather than reinvented, on the same reasoning as `Movie`,
`imdb` and `external_resources`.

```json
{
  "type": "Note",
  "tag": [{ "type": "Movie", "href": "https://moviebuff.example/movies/details/123/" }],
  "relatedWith": [
    { "id": "https://moviebuff.example/notes/<uuid>#status", "type": "Status", "status": "complete",
      "withRegardTo": "https://moviebuff.example/movies/details/123/",
      "attributedTo": "https://moviebuff.example/users/alice",
      "href": "https://moviebuff.example/notes/<uuid>",
      "published": "2026-08-11T09:15:00+00:00" },
    { "id": "https://moviebuff.example/notes/<uuid>#rating", "type": "Rating",
      "value": 4.5, "best": 5, "worst": 0, "withRegardTo": "…", "published": "…" },
    { "id": "https://moviebuff.example/notes/<uuid>#comment", "type": "Comment",
      "content": "Still the slowest hour I would happily lose again.",
      "withRegardTo": "…", "published": "…" }
  ]
}
```

- `Status` is always present; `status` is one of `wishlist`, `progress`,
  `complete`, `dropped`. A film's mark uses the same four words a show's does,
  while `movieAction` (`watched` / `watchlist`) is still published beside it.
- `Rating` appears only when a grade was given, and always declares the scale it
  was given on. A reader normalizes from `best` and `worst`, and assumes bounds
  of its own when they are missing.
- `Comment` appears only when something was written.
- `id` and `published` are on every piece: a reader reaches for both without
  checking first.

A piece's `id` is a fragment of the note's own address. The statement has no
page of its own here, and dereferencing it lands on the note it was made in.

Films and shows are broken into pieces by one module, `fedi/services/pieces.py`,
so the two cannot drift apart again.

Every published note also references its interaction collections
(ActivityPub §5.7, §5.8), which a peer may dereference:

```json
{
  "likes": { "id": "https://moviebuff.example/notes/<uuid>/likes", "type": "Collection" },
  "shares": { "id": "https://moviebuff.example/notes/<uuid>/shares", "type": "Collection" }
}
```

A server that does not understand any of this still receives a readable `Note`:
the `content` carries the same information as sanitized HTML, so the extension
is additive and never load-bearing.

## Verbs handled

Outgoing:

| Verb | When | Notes |
| --- | --- | --- |
| `Create` / `Update` | a viewing is logged, rated or reviewed; a movie is added to a watchlist | carries the `movie` extension |
| `Delete` | a viewing is removed | `object` is the note id |
| `Follow` | a member follows an actor | id minted once and reused across retries |
| `Undo` of `Follow` | unfollow, or withdrawal of a pending request | references the original `Follow` id (ActivityPub §6.10) |
| `Accept` | an inbound `Follow` is accepted | |
| `Reject` | an inbound `Follow` names an object that is not ours (ActivityPub §7.5) | |

Incoming, after the HTTP signature and digest are verified and never before:

| Verb | Effect |
| --- | --- |
| `Accept` | the pending relationship becomes accepted, and the author's outbox is queued for a first read |
| `Reject` | the pending relationship is dropped, so a refused request cannot stay pending for ever |
| `Follow` | a follower is recorded and an `Accept` is returned, or a `Reject` if the object is not one of ours |
| `Undo` of `Follow` | the follower is removed |
| `Create` / `Update` | the note is stored, **only** from an actor a local member follows |
| `Delete` | the named note is forgotten |

Anything else is acknowledged with `202` and not acted upon. The `Undo` and
`Delete` handlers accept their object either embedded or as a bare id, because
implementations send both.

Delivery is idempotent: stored rows are keyed on the activity `ap_id`, so the
same activity delivered twice leaves one row.

## Reading a remote collection

Reading an actor's outbox is how a newly followed account gets a history at all
— ActivityPub only delivers what is published after the follow. The walk treats
the collection as hostile input:

- at most 3 pages and 60 items per walk;
- at most 1 MiB read per page, with a 10 second timeout;
- `https` only, and every page must stay on the host that served the actor;
- the response must carry `application/activity+json`, or `application/ld+json`
  with the ActivityStreams profile;
- `first` is followed, then `next`, and a page already read ends the walk, so a
  collection pointing at itself terminates;
- both `orderedItems` and `items` are read (ActivityStreams 2.0 §5.2);
- an activity whose id is not on the author's host is discarded, so an outbox
  cannot publish under someone else's name.

An outbox is read only from a server that advertises MovieBuff through
NodeInfo, because only those notes can be interpreted as viewings. Any other
actor keeps a profile — display name, handle, avatar, and a bio reduced to an
HTML allowlist — and can still be followed and unfollowed like any other
ActivityPub actor.

