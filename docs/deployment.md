# Running a MovieBuff server

The examples use Debian or Ubuntu, a system user `moviebuff`, the code in
`/home/moviebuff/moviebuff` and nginx in front. [`deploy/`](../deploy/) has the systemd units and
the nginx site for that layout.

## What you need

- Debian 12 or Ubuntu 24.04 or later (Python 3.11+), PostgreSQL, Redis, nginx.
- `gettext`, or every page shows in English.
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
cp deploy/nginx/moviebuff.conf /etc/nginx/sites-available/      # replace example.com and the certificate paths
ln -s ../sites-available/moviebuff.conf /etc/nginx/sites-enabled/
nginx -t && systemctl reload nginx
```

Use the nginx site as it is: it sets the headers the application trusts, the upload size imports
need, and the short cache that keeps the server up when a post is boosted widely.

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
| `EMAIL_TLS_SERVER_NAME` | the name on the certificate of a mail server on this machine (`EMAIL_HOST=127.0.0.1`) |
| `WEBPUSH_PUBLIC_KEY`, `WEBPUSH_PRIVATE_KEY` | push notifications; `manage.py webpush_keys` makes a pair |
| `WEBPUSH_CONTACT` | a `mailto:` or `https://` address push services may write to; the server's address by default |
| `CELERY_PEER_READS_QUEUE` | a separate worker for reads from other servers (see Processes) |
| `SOURCE_URL` | where this server's code can be read; a modified MovieBuff must name its own (GNU AGPL) |
| `WIKIDATA_CONTACT` | an e-mail address or a page given to Wikimedia; the server's address by default |
| `RELEASE_CHECK_ENABLED` | `False` stops the daily check for a new release on Codeberg |
| `CACHE_DIR`, `EXPORT_DIR`, `JELLYFIN_PLUGIN_DIR` | to keep the cache, data exports and the Jellyfin plugin outside the code |

- Choose `ACTIVITYPUB_DOMAIN` once: other servers remember it, and changing it later loses every follow.
- `DJANGO_ENV=production` turns debug off; `DEBUG` is not read.
- Comments go on their own line: on a value line, everything after `=` is the value.
- The release check asks Codeberg once a day, with no account; Codeberg sees the server's IP address.

## Processes

| Unit | Role | If it stops |
|---|---|---|
| `moviebuff` | the web pages (gunicorn) | the site is down |
| `moviebuff-worker` | federation, mail, exports | federation stops, silently |
| `moviebuff-beat` | scheduled tasks | lists are not published, deletions and clean-ups never happen |
| `moviebuff-peer-reads` | optional: reads from other servers | |

Run one beat per server, never two. The Health tab of `/moderation/` shows the queues and when each
scheduled task last ran.

A separate worker for reads from other servers keeps slow servers from holding up deliveries. Start
it before setting the queue:

```bash
sudo systemctl enable --now moviebuff-peer-reads
echo 'CELERY_PEER_READS_QUEUE=peer-reads' >> .env
sudo systemctl restart moviebuff moviebuff-worker moviebuff-beat moviebuff-peer-reads
```

## Behind a bot challenge

With Anubis or another bot challenge in front of nginx:

- Let a recap's pictures through (`/recap/<key>/card.png`, `/recap/<key>/stories/<moment>.png`,
  `/recap/try/card.png`): link previews and other MovieBuff servers load them.
- Let the calendar feeds through, since calendar apps cannot pass a challenge, and keep their path
  out of the access log, as it holds a secret:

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

- Keep `/recap/try/` challenged like any page.

If you rate-limit the inboxes, allow bursts of 300 (`limit_req ... burst=300 nodelay`): relays
deliver in waves.

## Upgrade

Read the [changelog](../CHANGELOG.md) first: its Upgrading section lists what a release needs beyond
this. As `moviebuff`:

```bash
cd /home/moviebuff/moviebuff
sudo -u postgres pg_dump moviebuff | gzip > ~/moviebuff-$(date +%Y%m%d-%H%M%S).sql.gz
git fetch --tags origin
git checkout v0.2.0                     # the release you upgrade to
venv/bin/pip install -r requirements.txt
venv/bin/python manage.py fetch_frontend_assets
venv/bin/python manage.py collectstatic --noinput
venv/bin/python manage.py migrate --noinput
venv/bin/python manage.py compilemessages --ignore=venv
venv/bin/python manage.py check --deploy
sudo systemctl restart moviebuff moviebuff-worker moviebuff-beat   # and moviebuff-peer-reads
```

- Restart every service, or one keeps running the old code.
- To go back, check out the previous release, and restore the dump if migrations ran.
- There is no automatic backup: set one up.
- The staff who manage the server are told of each new release in their notifications and by
  e-mail. A fork or unpushed code is told nothing.

## Check

```bash
systemctl status moviebuff moviebuff-worker moviebuff-beat
journalctl -u moviebuff -u moviebuff-worker --since '5 min ago' -p err
curl -s https://example.com/nodeinfo/2.1 | head -c 200    # shows the version
```

The version is also at the bottom of every page.

## The Jellyfin plugin

Members add `https://example.com/jellyfin/manifest.json` to their Jellyfin. The plugin is built,
not stored in git, so copy it after each build or that address answers 404. Building needs Python 3
and the [.NET 10 SDK](https://dotnet.microsoft.com/download/dotnet/10.0), on any machine:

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
| `backfill_wikidata_ids [--limit N] [--dry-run]` | read every Wikidata identifier at once (beat does 1000 titles of each kind nightly) |
| `backfill_genres` | once, on a server older than the genre filters |
| `disable_two_factor <username>` | a member lost their phone and backup codes; check who is asking |

Commands a release needs once are in the changelog's Upgrading section.

- Erase an account from the admin, or with `users.services.erase_account(user)`, never `user.delete()`.
- Titles and a member's series entries cannot be deleted from the admin: other servers would never
  hear of it. Fold a duplicate movie into the older one with
  `movies.merging.merge_movies(keep=…, drop=…)`.
- `EXPORT_DIR` holds members' personal data for seven days: keep it out of nginx and out of backups.
- Without git, install from a release archive, and keep the virtualenv, `.env`, `STATIC_ROOT`,
  `CACHE_DIR`, `EXPORT_DIR` and beat's schedule file outside the code.
