# Federation

The wire format, field by field, is in [docs/federation.md](docs/federation.md).

## Supported federation protocols and standards

- [ActivityPub](https://www.w3.org/TR/activitypub/) (server to server)
- [ActivityStreams 2.0](https://www.w3.org/TR/activitystreams-core/)
- [WebFinger](https://datatracker.ietf.org/doc/html/rfc7033), with
  [host-meta](https://datatracker.ietf.org/doc/html/rfc6415) pointing to it
- [HTTP Signatures](https://datatracker.ietf.org/doc/html/draft-cavage-http-signatures-12)
  (draft-cavage-12, as Mastodon implements it). HTTP Message Signatures (RFC 9421) are not read.
- [NodeInfo](https://nodeinfo.diaspora.software/) 2.0 and 2.1
- [NeoDB's ActivityPub extensions](https://neodb.net/internals/activitypub/) for titles, entries
  and lists

## Supported FEPs

- [FEP-67ff: FEDERATION.md](https://codeberg.org/fediverse/fep/src/branch/main/fep/67ff/fep-67ff.md)
- [FEP-f1d5: NodeInfo in Fediverse Software](https://codeberg.org/fediverse/fep/src/branch/main/fep/f1d5/fep-f1d5.md)
- [FEP-2677: Identifying the Application Actor](https://codeberg.org/fediverse/fep/src/branch/main/fep/2677/fep-2677.md)
- [FEP-d556: Server-Level Actor Discovery Using WebFinger](https://codeberg.org/fediverse/fep/src/branch/main/fep/d556/fep-d556.md)
- [FEP-5feb: Search indexing consent for actors](https://codeberg.org/fediverse/fep/src/branch/main/fep/5feb/fep-5feb.md):
  `indexable` is published, always equal to `discoverable`. MovieBuff has no search of posts.
- [FEP-22b6: Linking an ActivityPub Object to a HTML page and back](https://codeberg.org/fediverse/fep/src/branch/main/fep/22b6/fep-22b6.md):
  the page of a post written here links to its object with `<link rel="alternate">`. Profiles,
  titles and lists do not.

## ActivityPub in MovieBuff

- Each member is a `Person`. The server is an `Application` at `/actor`, which signs the fetches
  made for no particular member and the reports sent to other servers.
- An entry (a viewing, a grade, a review, a watchlist entry, a series' standing) is a `Note` whose
  `content` reads as a post anywhere. The title travels in `tag` (`Movie`, `TVShow`, `TVSeason`)
  and the entry in `relatedWith` (`Status`, `Rating`, `Comment`), in NeoDB's vocabulary.
  MovieBuff adds no activity type. Its own properties are under `https://moviebuff.social/ns#`.
- Every title has a document of its own, carrying the ids it is known by at TMDB, IMDb, Wikidata
  and other catalogues. Two servers agree on a title through those ids, never by parsing each
  other's URLs.
- A list of titles is a `Note` carrying NeoDB's `Shelf`.
- Visibility follows Mastodon's four levels (public, unlisted, followers, direct), written in `to`
  and `cc` as Mastodon writes them.
- A followers-only or direct post is served only to a GET signed by an account allowed to read it,
  with a key this server already holds.
- NodeInfo lists `neodb` in `protocols` beside `activitypub`: NeoDB reads it to recognise a
  catalogue server.
- The verbs sent and accepted are listed under [Verbs](docs/federation.md#verbs).

## Interoperability

Tested by hand against Mastodon and NeoDB. What does not cross is listed under
[Known limits](docs/federation.md#known-limits).

## Additional documentation

- [docs/federation.md](docs/federation.md): the wire format in full
- [Mastodon's ActivityPub documentation](https://docs.joinmastodon.org/spec/activitypub/)
