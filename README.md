# MovieBuff

<p>
<a href="https://install-app.yunohost.org/?app=moviebuff"><img src="https://install-app.yunohost.org/install-with-yunohost.svg" alt="Install MovieBuff with YunoHost" height="40"></a>
<a href="https://translate.codeberg.org/engage/moviebuff/"><img src="https://translate.codeberg.org/widget/moviebuff/site/287x66-black.png" alt="Translation status" height="40"></a>
</p>

A federated film and television diary. Log what you watch, rate it, review it,
keep a watchlist — and follow the people whose taste you trust, wherever their
account happens to live.

MovieBuff is part of the Fediverse: it speaks
[ActivityPub](https://www.w3.org/TR/activitypub/), so an account here can be
followed from any server that does — Mastodon, Pixelfed, Misskey, Pleroma and
their kin — and what it logs is written in the vocabulary catalogue servers such
as [NeoDB](https://neodb.social) already read. A viewing logged here is an
ordinary post: it travels, and it stays yours.

Running at [moviebuff.social](https://moviebuff.social).

## What it does

- **A diary, not a database.** Every viewing is a dated entry, with an optional
  half-star grade and a review; watch it again and it is logged again.
- **Films and series in one place**, seasons and episodes included, catalogued
  from TMDB. One search, one profile, one set of shelves.
- **Cast and crew** on every title, and a page for each person with their
  filmography.
- **Series without spoilers.** What people say past the episode you reached is
  folded until you open it.
- **One search box** for titles, people, accounts on any server, hashtags and
  pasted links.
- **Shelves worth browsing** — Watched, Watching, Watchlist — sorted and
  filtered by decade, genre, films or series.
- **A calendar** of the episodes and releases coming for what is on your
  shelves, dated for your country.
- **Where to watch**: the services that carry a title where you live.
- **Lists** of films and series, private or public, shared with other members,
  published to the Fediverse.
- **Follow anyone, anywhere.** Follows, likes, boosts and replies cross servers;
  the reviews of accounts you follow show on the title's page here.
- **Notifications** that say which post they are about, pushed to your phone if
  the server allows it.
- **Bring your history** from Letterboxd, Trakt, MyAnimeList, Jellyfin, Plex or
  Tautulli, and **connect Jellyfin or Plex** so what you watch logs itself.
- **Installs like an app**, in English or French, light or dark.
- **A server its moderators can run**: sign-ups and invitations, reports,
  roles, limits and suspensions, here and for other servers.
- **Your data stays yours**: export it, or delete your account.

Every feature in detail: [docs/features.md](docs/features.md).

## Running a server

You need Linux, Python 3.11 or later, PostgreSQL, Redis, a web server in front
and a [TMDB](https://www.themoviedb.org/settings/api) API key.
[docs/deployment.md](docs/deployment.md) walks through installing, configuring
and upgrading a server; ready-made systemd units and an nginx site are in
[deploy/](deploy/).

On [YunoHost](https://yunohost.org), MovieBuff is in the app catalogue and
installs in a few clicks ([package](https://github.com/YunoHost-Apps/moviebuff_ynh)).

## Documentation

- [Running a server](docs/deployment.md)
- [What it does, in detail](docs/features.md)
- [Federation](docs/federation.md) — the wire format, the verbs, how two
  servers agree on which film they mean
- [Translations](docs/translations.md)
- [Theming](docs/theming.md)
- [Changelog](CHANGELOG.md)

## Contributing

Development happens on [Codeberg](https://codeberg.org/retiolus/moviebuff) —
issues and patches there. Code, comments and source strings are in English.

Translations happen on
[Codeberg Translate](https://translate.codeberg.org/engage/moviebuff/): pick
your language there, no Git needed.

Django 5.2, server-rendered templates with a little HTMX, PostgreSQL, and a
Celery worker on Redis for everything that leaves the machine. To work on it:

```bash
make db      # PostgreSQL 17 in Docker, the database env/.env.dev names
make test    # the test suite, in parallel (make test TESTS=fedi for one app)
```

## License

GNU Affero General Public License v3.0 or later — see [LICENSE](LICENSE). The Jellyfin plugin in
`jellyfin-plugin/` stays under the GNU General Public License v3, as Jellyfin is.
