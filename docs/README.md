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

When receiving remote `Create` or `Update` activities, MovieBuff inspects this
`movie` extension on `Note` objects. If a `tmdb_id` or `imdb_id` is provided, the
code calls the internal `ensure_movie` helper (``fedi.utils.ensure_movie``) to
create or look up the corresponding database record. Any missing metadata is
completed via the TMDb API so that fields like `title`, `overview`,
`release_date`, or `tmdb_poster_path` are available. This behaviour relies on
ActivityStreams 2.0 Core §3.3 (*Extensibility*).

MovieBuff may also include non-standard top-level `rating` and `review`
properties on `Note` objects. These extensions are permitted by
ActivityStreams 2.0 Core §5 (*Extensibility*).

