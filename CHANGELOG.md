# Changelog

What changed from one release to the next, for the people who run a server and
the people who use one. A release is a `vX.Y.Z` tag on `main`; versions follow
[Semantic Versioning](https://semver.org), and while they start with 0 any
release may change the schema or the wire format — **Upgrading** says what that
asks of a server. The format follows [Keep a Changelog](https://keepachangelog.com).

## 0.1.1 — 2026-11-12

### Changed

- A new logo: a film reel whose holes are linked like the servers of the
  Fediverse, with its film unrolling towards you. It is the browser tab's icon,
  the installed app's, the launch screen's and the site header's, drawn in amber
  on the dark theme and in night blue on the light one.

### Fixed

- Mail sent through a mail server on the same machine no longer fails its
  certificate check when the certificate carries the public domain:
  `EMAIL_TLS_SERVER_NAME` names that domain, and the certificate is still
  checked in full.
- A review from another server that its author put a warning over is folded
  under that warning on the film's or the series' page, as it already was in
  the feeds. Reviews already received get their warning back when the server
  migrates.

## 0.1.0 — 2026-11-10

The first release. MovieBuff has run at moviebuff.social since 2025; what it
does by now is described in [docs/features.md](docs/features.md).

### Added

- Cast and crew on every film, series, season and episode, and a page for each
  person with their biography and a filmography sorted and filtered like a shelf.
- The search finds actors, directors and writers as well as titles.
- Genres are named in the reader's language.
- Catalogue servers such as NeoDB are told a title's directors, writers and
  lead actors.
- Every page says which version of MovieBuff serves it, in its footer beside a
  link to the source code, and NodeInfo says it to other servers: the release,
  or how many commits past it and which one.

### Upgrading

- `MOVIEBUFF_VERSION` is no longer read: the version comes from Git. Delete the
  line from `.env`. A server installed from a release archive rather than a
  clone reads it from `moviebuff/VERSION`, which the archive fills in.
- Titles already held get their cast and crew the first time their page is
  opened after a day: there is nothing to run.
