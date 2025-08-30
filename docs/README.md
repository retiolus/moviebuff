# MovieBuff ActivityPub extensions

MovieBuff extends ActivityStreams objects with a `movie` property when
publishing notes related to a film. This is permitted by ActivityStreams 2.0
Core (§3.3 *Extensibility*), which allows additional, non-standard
properties.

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

MovieBuff may also include non-standard top-level `rating` and `review`
properties on `Note` objects. These extensions are permitted by
ActivityStreams 2.0 Core §5 (*Extensibility*).

