# Running a MovieBuff server

Installing, configuring, upgrading and looking after a server. The examples use a
Debian or Ubuntu machine, a system user `moviebuff`, the code in
`/home/moviebuff/moviebuff` and nginx in front; [`deploy/`](../deploy/) holds the
systemd units and the nginx site for that layout.

## What you need

- Debian 12 or Ubuntu 24.04 or later (Python 3.11+), PostgreSQL, Redis, nginx.
- `gettext`: without it the translations are never built and everything shows in English.
- A [TMDB API key](https://www.themoviedb.org/settings/api).
- A domain with HTTPS: signing in does not work over plain HTTP.

## Install

```bash
sudo apt install python3 python3-venv git gettext redis-server postgresql nginx
sudo adduser --system --group --home /home/moviebuff moviebuff
sudo -u postgres createuser --pwprompt moviebuff
sudo -u postgres createdb -O moviebuff moviebuff
```

As `moviebuff`:

```bash
cd /home/moviebuff
git clone https://codeberg.org/retiolus/moviebuff.git
cd moviebuff
git checkout "$(git describe --tags --abbrev=0 --match 'v[0-9]*')"   # the latest release
python3 -m venv venv
venv/bin/pip install -r requirements.txt
cp env/.env.prod .env                                               # fill it in: see Configure
venv/bin/python manage.py fetch_frontend_assets
venv/bin/python manage.py collectstatic --noinput
venv/bin/python manage.py migrate
venv/bin/python manage.py createsuperuser
venv/bin/python manage.py compilemessages --ignore=venv
venv/bin/python manage.py check --deploy
```

As root:

```bash
cp deploy/systemd/*.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now moviebuff moviebuff-worker moviebuff-beat
cp deploy/nginx/moviebuff.conf /etc/nginx/sites-available/      # set your domain in it
ln -s ../sites-available/moviebuff.conf /etc/nginx/sites-enabled/
nginx -t && systemctl reload nginx
```

## Configure

`.env` in the code directory; the environment wins over it.
[`env/.env.example`](../env/.env.example) explains every variable.

| Required | |
|---|---|
| `SECRET_KEY` | long and random |
| `DATABASE_URL` | `postgresql://moviebuff:password@localhost:5432/moviebuff` |
| `CELERY_BROKER_URL` | `redis://localhost:6379/0` |
| `ALLOWED_HOSTS`, `DOMAIN_NAME` | `example.com` |
| `CSRF_TRUSTED_ORIGINS`, `ACTIVITYPUB_DOMAIN` | `https://example.com` |
| `TMDB_API_KEY` | |
| `STATIC_ROOT` | where nginx serves `/static/` from |
| `TRUSTED_PROXIES` | `127.0.0.1,::1` behind the nginx site in `deploy/` |

| Optional | |
|---|---|
| `REGISTRATION_MODE` | `approval` (default), `open` or `closed`, until a moderator picks one in `/moderation/` |
| `EMAIL_HOST` and the other `EMAIL_*` | sends mail: address confirmation, answers to sign-ups and reports |
| `EMAIL_TLS_SERVER_NAME` | the name a mail server on this machine (`EMAIL_HOST=127.0.0.1`) has on its certificate |
| `WEBPUSH_PUBLIC_KEY`, `WEBPUSH_PRIVATE_KEY` | push notifications; `manage.py webpush_keys` makes a pair |
| `WEBPUSH_CONTACT` | a `mailto:` address, or an `https://` one with no path, that push services may write to; the server's address otherwise, and instead of one they refuse (`manage.py check` warns) |
| `CELERY_PEER_READS_QUEUE` | a separate worker for reads from other servers (see Processes) |
| `SOURCE_URL` | where the code this server runs can be read, linked from every page and NodeInfo; a server running a modified MovieBuff must name its own (GNU AGPL); the official repository otherwise |
| `WIKIDATA_CONTACT` | an e-mail address or a page, named to Wikimedia in every request to Wikidata; the server's address otherwise |
| `RELEASE_CHECK_ENABLED` | `False` stops the daily question to Codeberg about a newer release (see below) |
| `CACHE_DIR`, `EXPORT_DIR`, `JELLYFIN_PLUGIN_DIR` | to keep the cache, data exports and the Jellyfin plugin outside the code directory |

Before you start:

- **Choose `ACTIVITYPUB_DOMAIN` for good.** Other servers remember it; changing it later loses every follow.
- `DJANGO_ENV=production` is what turns debug off; `DEBUG` is not read.
- Comments go on their own line: on a value line, everything after `=` is the value.
- **The server asks Codeberg about new releases**, once a day and when a worker starts on a
  new version: the official repository's tags, whether the commit this server runs is in the
  history of `main`, and the changelog of a newer release. The requests carry no account and name only `MovieBuff`,
  but Codeberg sees the server's IP address. `RELEASE_CHECK_ENABLED=False` sends nothing.

## Processes

| Unit | Role | If it stops |
|---|---|---|
| `moviebuff` | the web pages (gunicorn) | the site is down |
| `moviebuff-worker` | everything sent to or received from other servers, mail, exports | **federation stops, silently** |
| `moviebuff-beat` | scheduled tasks (`CELERY_BEAT_SCHEDULE`) | lists are not published, account deletions and clean-ups never happen |
| `moviebuff-peer-reads` | optional: reads from other servers, on their own worker | — |

- Run **one beat** per server, never two. Restart it after an upgrade that adds a scheduled task.
- The *Health* tab of `/moderation/` shows the queues and when each scheduled task last ran.
- **A separate worker for reads from other servers** keeps slow servers from holding up deliveries.
  Start the worker first, then set the queue, or messages wait in a queue nobody reads:

```bash
sudo systemctl enable --now moviebuff-peer-reads
echo 'CELERY_PEER_READS_QUEUE=peer-reads' >> .env
sudo systemctl restart moviebuff moviebuff-worker moviebuff-beat moviebuff-peer-reads
```

## Behind nginx

[`deploy/nginx/moviebuff.conf`](../deploy/nginx/moviebuff.conf) is ready to use. Writing your own:

- Set `X-Forwarded-Proto $scheme` yourself; without it, the site redirects to itself forever.
- Append `X-Forwarded-For` with `$proxy_add_x_forwarded_for` and set `TRUSTED_PROXIES`; otherwise
  every visitor shares one rate limit.
- Don't add a `Content-Security-Policy`: MovieBuff sends its own, and a second one breaks the pages.
- Allow uploads of 34 MB (`client_max_body_size`) for imports: a Tautulli history may weigh 32.
- If you limit the inboxes (`/inbox`, `/users/<name>/inbox`) by address, let a relay's waves in:
  about 5 requests a second with a burst of 300 (`limit_req ... burst=300 nodelay`). A worker of
  two processes takes about two minutes over such a wave, imports and deliveries waiting behind.
- Compress stylesheets and scripts (`gzip_types`), and let browsers keep the hashed files under
  `/static/` for good: their names change with their content.
- Let `/robots.txt` through to the application, which keeps AI crawlers off the site and
  every crawler off the pages that would read TMDB for titles the server does not hold.
- Cache ActivityPub objects, a post's replies, likes and shares, follow lists, WebFinger and
  NodeInfo for the time their `Cache-Control` allows, with `proxy_cache_lock`: a boost brings
  hundreds of servers for the same post within seconds, more than the workers answer before those
  servers give up. Keep JSON only, never an outbox nor a request carrying a cookie; leave out
  `proxy_cache_valid`, which would keep what the application does not mark public, and
  `proxy_cache_use_stale updating`, which keeps serving a deleted post.
- **A recap before signing up** is off until a moderator ticks it in Administration › Settings:
  each visitor's history is then looked up on TMDB with this server's key, and a visitor reading
  their Plex or Jellyfin has this server call plex.tv or their server. Below the box, how
  many files one address and everybody may send a day, and how many titles of each are read.
  Behind a bot challenge such as Anubis, keep `/recap/try/` challenged like any page: its form is
  only sent with the token that page hands out.
- Behind a bot challenge such as Anubis, let a recap's pictures through (`/recap/<key>/card.png`,
  `/recap/<key>/stories/<moment>.png`, `/recap/try/card.png`): link previews and the readers of
  other MovieBuff servers load them.
- Behind a bot challenge such as Anubis, let the calendar feeds through: calendar apps call
  themselves Mozilla and cannot pass one. Keep your per-address `limit_req` on it, and its path,
  which holds a secret, out of the access log:

  ```nginx
  location ~ "^/calendar/[A-Za-z0-9_-]{20,64}\.ics$" {
      access_log off;
      proxy_pass http://127.0.0.1:8000;
      proxy_set_header Host              $host;
      proxy_set_header X-Forwarded-Proto $scheme;
      proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
      proxy_read_timeout 60s;
  }
  ```

## Upgrade

Read the [changelog](../CHANGELOG.md) first: **Upgrading** lists anything a release needs beyond
this. As `moviebuff`:

```bash
cd /home/moviebuff/moviebuff
sudo -u postgres pg_dump moviebuff | gzip > ~/moviebuff-$(date +%Y%m%d-%H%M%S).sql.gz
git fetch --tags origin
git checkout v0.2.0                     # or: git checkout main && git pull --ff-only
venv/bin/pip install -r requirements.txt
venv/bin/python manage.py fetch_frontend_assets
venv/bin/python manage.py collectstatic --noinput
venv/bin/python manage.py migrate --noinput
venv/bin/python manage.py compilemessages --ignore=venv
venv/bin/python manage.py check --deploy
sudo systemctl restart moviebuff moviebuff-worker moviebuff-beat   # and moviebuff-peer-reads
```

- Restart **every** service, or one keeps running the old code.
- Run `collectstatic` first: pages name static files by the manifest it writes, and without it
  every page fails.
- Whoever manages the server (the role that changes its settings, and superusers) is told of
  a newer official release under the notifications' Server tab, by e-mail, and atop the
  administration; the health page says where the server stands, as soon as the worker has
  restarted. A server whose commit is not in the history of `main` — a fork, a branch, or code
  never pushed — is told nothing.
- To go back: check out the previous release, and restore the dump if migrations ran.
- There is no automatic backup: set one up.

## Check

```bash
systemctl status moviebuff moviebuff-worker moviebuff-beat
journalctl -u moviebuff -u moviebuff-worker --since '5 min ago' -p err
curl -s https://example.com/nodeinfo/2.1 | head -c 200    # shows the version
```

The version is also at the bottom of every page.

## The Jellyfin plugin

Members add `https://example.com/jellyfin/manifest.json` to their Jellyfin. The plugin is built,
not stored in git, so copy it after each build or that address answers 404:

```bash
python3 jellyfin-plugin/package.py --base https://example.com/jellyfin --notes "…"
tar cz -C jellyfin-plugin/dist . | ssh example.com 'tar xz -C /home/moviebuff/moviebuff/jellyfin-plugin/dist'
```

Copy the whole directory: older Jellyfin versions need older builds.

## Maintenance

`venv/bin/python manage.py <command>`:

| Command | When |
|---|---|
| `prune_remote_posts [--dry-run]` | delete other servers' posts nobody here follows or interacted with |
| `refresh_remote_batch --limit 100` | refresh copies of remote profiles and posts |
| `sweep_farewells [--dry-run]` | after the worker was down, to send pending account deletions |
| `warm_calendar [--dry-run]` | catch up release dates (beat does it nightly) |
| `backfill_wikidata_ids [--limit N] [--dry-run]` | file every identifier Wikidata gives the catalogue at once (beat does 1000 titles of each kind nightly) |
| `backfill_genres` | once, on a server older than the genre filters |
| `backfill_catalogue [--limit N]` | once, on a server older than 0.6.0: reads from TMDB the films members keep that were never read whole, the series they keep without an episode length, and every title not yet sorted by kind of sensitive title, one call per title, about five a second, saying how far it is every 500, so run it in batches with `--limit` (the titles read) and again until it reads 0; a title TMDB no longer has is named and counts as none of the kinds from then on; one TMDB does not answer for is named and passed, and twenty in a row stop the run; until then a title counts as none of the sensitive kinds, and a year leaves out what it lacks |
| `remember_follow_accounts` | once, on a server from before the account search read every account that follows or is followed |
| `recheck_open_imports` | once, on upgrading to 0.6.2: sends the doubtful rows of the Letterboxd imports waiting for review back to the lookup, sparing those the member ticked or picked; the worker looks them up again in a few minutes |
| `restore_cut_reviews [--dry-run]` | once, on a server from before imports kept reviews whole: gives back the imported reviews cut at 500 or 2,000 characters or left in Letterboxd's HTML, untouched since, sending nothing |
| `announce_default_avatars [--dry-run]` | once, on a server from before members without a picture went out with the MovieBuff mark: sends their followers the profile that carries it |
| `disable_two_factor <username>` | a member lost their phone and backup codes; check who is asking |

- Erase an account from the admin, or with `users.services.erase_account(user)`, never `user.delete()`.
- Movies, series, seasons and episodes cannot be deleted from the admin, nor a member's series entries: no other server would hear of it. Fold a duplicate movie into the older with `movies.merging.merge_movies(keep=…, drop=…)`.
- `EXPORT_DIR` holds members' personal data for seven days: keep it out of nginx and out of backups.
- Without git (code copied in place), install from a release archive, and keep the virtualenv,
  `.env`, `STATIC_ROOT`, `CACHE_DIR`, `EXPORT_DIR` and beat's schedule file outside the code.
