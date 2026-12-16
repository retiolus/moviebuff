# MovieBuff

<p>
<a href="https://codeberg.org/retiolus/moviebuff/releases"><img src="https://img.shields.io/gitea/v/release/retiolus/moviebuff?gitea_url=https%3A%2F%2Fcodeberg.org&label=release" alt="Latest release"></a>
<a href="LICENSE"><img src="https://img.shields.io/badge/license-AGPL--3.0-blue" alt="License: AGPL-3.0"></a>
<a href="https://buymeacoffee.com/retiolus"><img src="https://img.shields.io/badge/Buy%20me%20a%20coffee-FFDD00?logo=buymeacoffee&logoColor=black" alt="Buy me a coffee"></a>
</p>
<p>
<a href="https://install-app.yunohost.org/?app=moviebuff"><img src="https://install-app.yunohost.org/install-with-yunohost.svg" alt="Install MovieBuff with YunoHost" height="40"></a>
<a href="https://translate.codeberg.org/engage/moviebuff/"><img src="https://translate.codeberg.org/widget/moviebuff/site/287x66-black.png" alt="Translation status" height="40"></a>
<a href="https://alternativeto.net/software/moviebuff/about/"><img src="https://alternativeto.net/static/badges/badge-compact-color.svg" alt="MovieBuff on AlternativeTo" height="40"></a>
</p>

A diary of the movies and series you watch, on the Fediverse. Log, rate and review what you watch,
keep a watchlist, and follow people on Mastodon, NeoDB or any other
[ActivityPub](https://www.w3.org/TR/activitypub/) server.

![A movie page in the light theme and a library in the dark theme](https://retiolus.net/img/moviebuff-light-and-dark.jpg)

Running at [moviebuff.social](https://moviebuff.social).

- A diary of viewings, grades and reviews, for movies, series, seasons and episodes.
- Shelves, lists, a release calendar and a recap of your year.
- Follows, likes, boosts and replies with any Fediverse server.
- Imports from Letterboxd, Trakt, MyAnimeList, Jellyfin, Plex and Tautulli; Jellyfin and Plex log
  what you watch as you watch it.
- Moderation tools for whoever runs a server.

More in [docs/features.md](docs/features.md).

## Running a server

You need Linux, Python 3.11 or later, PostgreSQL, Redis, nginx and a
[TMDB](https://www.themoviedb.org/settings/api) API key. See [docs/deployment.md](docs/deployment.md).

On [YunoHost](https://yunohost.org), MovieBuff is in the app catalogue.

## Documentation

- [Features](docs/features.md)
- [Running a server](docs/deployment.md)
- [Federation](docs/federation.md)
- [Translations](docs/translations.md)
- [Theming](docs/theming.md)
- [Changelog](CHANGELOG.md)

## Contributing

Issues and patches on [Codeberg](https://codeberg.org/retiolus/moviebuff). Translations on
[Codeberg Translate](https://translate.codeberg.org/engage/moviebuff/), no Git needed.

Django 5.2, HTMX, PostgreSQL, and a Celery worker on Redis.

```bash
make db      # PostgreSQL 17 in Docker
make test    # the test suite (make test TESTS=fedi for one app)
```

## License

GNU AGPL v3.0 or later, see [LICENSE](LICENSE). The Jellyfin plugin in `jellyfin-plugin/` is under
the GNU GPL v3, as Jellyfin is.
