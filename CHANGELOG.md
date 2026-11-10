# Changelog

What changed from one release to the next, for the people who run a server and
the people who use one. A release is a `vX.Y.Z` tag on `main`; versions follow
[Semantic Versioning](https://semver.org), and while they start with 0 any
release may change the schema or the wire format — **Upgrading** says what that
asks of a server. The format follows [Keep a Changelog](https://keepachangelog.com).

## Unreleased

The first release. MovieBuff has run at moviebuff.social since 2025; what it
does by now is described in [docs/features.md](docs/features.md).

### Added

- Every page says which version of MovieBuff serves it, in its footer beside a
  link to the source code, and NodeInfo says it to other servers: the release,
  or how many commits past it and which one.

### Upgrading

- `MOVIEBUFF_VERSION` is no longer read: the version comes from Git. Delete the
  line from `.env`. A server installed from a release archive rather than a
  clone reads it from `moviebuff/VERSION`, which the archive fills in.
