# Running a MovieBuff server

What follows is what is specific to MovieBuff. Installing NGINX, obtaining a
certificate and configuring a firewall are the same here as for any other Django
site, and are not repeated.

## 1. What you need

- Debian or Ubuntu, Python 3.13, and a dedicated system user owning the code
  (`moviebuff`, home `/home/moviebuff`, in the examples below).
- `gettext` — `compilemessages` needs `msgfmt`. Without it the French catalogue
  is never built and the interface silently serves English, with no error.
- **Redis**, which is not optional: MovieBuff refuses to start without
  `CELERY_BROKER_URL`.
- **PostgreSQL** in production. SQLite is the development default.
- A **TMDB API key** — the catalogue has no other source.

```bash
sudo apt install python3 python3-venv git gettext redis-server postgresql
sudo -u postgres createuser --pwprompt moviebuff
sudo -u postgres createdb -O moviebuff moviebuff
```

## 2. Code and environment

```bash
git clone https://codeberg.org/retiolus/moviebuff.git
cd moviebuff
python3 -m venv venv
venv/bin/pip install -r requirements.txt
cp env/.env.prod .env      # or env/.env.dev
```

Set at least `SECRET_KEY`, `ALLOWED_HOSTS`, `CSRF_TRUSTED_ORIGINS`,
`STATIC_ROOT`, `TMDB_API_KEY`, `ACTIVITYPUB_DOMAIN`, `DATABASE_URL` and
`CELERY_BROKER_URL`. `env/.env.example` describes every variable.

```env
DATABASE_URL=postgresql://moviebuff:password@localhost:5432/moviebuff
CELERY_BROKER_URL=redis://localhost:6379/0      # redis://:<password>@… if set
```

Three things surprise people:

- **`DEBUG` is inert.** It is derived from `DJANGO_ENV` (`production` means
  `False`) and never read from the environment. `DJANGO_ENV` is the switch.
- **`env/.env.prod` sets `AUTO_FETCH_ASSETS=False`**, which turns
  `fetch_frontend_assets` into a no-op — a production box should not reach a CDN
  on its own. Fetch the vendored files with the setting temporarily on, or copy
  `static/vendor/` from elsewhere. Without them every page loads unstyled.
- **`ACTIVITYPUB_DOMAIN` is chosen once**, before the first account exists. An
  actor's id is its address on the network: remote servers have stored the old
  one, their followers point at it, and every activity already published
  references it. Local rows are rewritten as actors are touched; nothing can
  tell other servers to follow the move. Changing it costs the existing
  relationships.

Per-account signing keys are created on their own. A server-wide key is needed
only for signed fetches (`FEDI_SIGNED_FETCH_ENABLED=True`): generate an RSA pair,
put the private half in `FEDI_SIGNED_FETCH_PRIVATE_KEY`, and publish the public
half at `FEDI_SIGNED_FETCH_KEY_ID`.

## 3. Prepare the database and the assets

```bash
venv/bin/python manage.py migrate
venv/bin/python manage.py createsuperuser
AUTO_FETCH_ASSETS=True venv/bin/python manage.py fetch_frontend_assets
venv/bin/python manage.py collectstatic --noinput
venv/bin/python manage.py compilemessages
```

Run `migrate` **first**. On PostgreSQL the project refuses to start until the
database has been prepared: `moviebuff/apps.py` looks for a `db.bak` sentinel at
every start-up and raises `ImproperlyConfigured` when it is missing — the check
exempts itself only for `migrate` and `migrate_sqlite_to_postgres`. On an
installation that never had SQLite, create it once: `touch db.bak`.

`fetch_frontend_assets` downloads Bootstrap, Bootstrap Icons and htmx into
`static/vendor/`, each checked against a pinned SHA-256, so nothing reaches the
site from a CDN at runtime and a tampered download fails loudly.

`compilemessages` has to run on every machine: the `.mo` files are not in the
repository, only the `.po`. Adding or changing a translated string is a separate
workflow — see [translations.md](translations.md).

## 4. Run it

Development needs two processes:

```bash
celery -A moviebuff worker -l info
python manage.py runserver
```

Production runs the same two under systemd — `moviebuff.service` calling
`venv/bin/gunicorn moviebuff.wsgi:application --bind 127.0.0.1:8000 --workers 3`,
and `moviebuff-worker.service` calling `venv/bin/celery -A moviebuff worker -l
info` with `After=redis-server.service`. Both run as the `moviebuff` user with
`WorkingDirectory=/home/moviebuff/moviebuff`.

**The worker is not optional.** Every outgoing activity leaves through it —
follow requests, unfollows, the read of a followed account's outbox, every
delivery to a remote inbox — and every inbound activity is processed there once
its signature is verified. Stop it and the site keeps serving pages while
federation stops dead, without an error anywhere: rows pile up in
`fedi_fedidelivery` and `fedi_fediinboxactivity` and nothing is logged.

Behind a reverse proxy, serve `STATIC_ROOT` at `/static/` and pass `Host` and
`X-Forwarded-Proto` through — federation URLs are built from what the proxy
reports. **HTTPS is required, not a hardening step to postpone**: under
`DJANGO_ENV=production` the session and CSRF cookies are marked secure, so over
plain HTTP nobody can sign in at all, and `ACTIVITYPUB_DOMAIN` must be an `https`
URL or the settings module raises on import.

`X-Forwarded-Proto` is neither a nicety nor something to relay: the proxy writes
it itself, from the connection it accepted.

```nginx
proxy_set_header Host              $host;
proxy_set_header X-Forwarded-Proto $scheme;
```

Production reads the scheme off that header and nothing else
(`SECURE_PROXY_SSL_HEADER`), then answers whatever it has decided is insecure
with a 301 (`SECURE_SSL_REDIRECT`). Two ways to get it wrong, one symptom each:

- **Left out.** Every request reads as plain HTTP and is redirected to the
  address it just came from. The browser stops at a redirect loop
  (`ERR_TOO_MANY_REDIRECTS`), across the whole site, with a certificate that is
  working perfectly.
- **Relayed from the caller.** nginx hands the upstream any request header it
  was not told about, so without the line above a caller sends its own
  `X-Forwarded-Proto: https` over port 80 and is believed: the redirect stands
  aside, and the session and CSRF cookies go out in the clear.

`$scheme` rather than a literal `https` for the same reason — it is the
connection nginx accepted, not a claim about the one it hopes for.

## 5. Checks

```bash
systemctl status moviebuff moviebuff-worker           # both active
curl -s https://example.com/nodeinfo/2.0 | head -c 200   # JSON naming MovieBuff
curl -so /dev/null -w '%{http_code}\n' https://example.com/manifest.webmanifest
```

A manifest that does not answer `200` means the site will not offer to install.

## 6. Updating a running server

In this order, as the user that owns the code. Skipping a step is the usual
cause of a deployment that "worked" but behaves oddly.

```bash
cd /home/moviebuff/moviebuff
sudo -u postgres pg_dump moviebuff | gzip > ~/moviebuff-$(date +%Y%m%d-%H%M%S).sql.gz
git pull <remote> main
venv/bin/pip install -r requirements.txt
venv/bin/python manage.py migrate --noinput
venv/bin/python manage.py fetch_frontend_assets
venv/bin/python manage.py collectstatic --noinput
venv/bin/python manage.py compilemessages
sudo systemctl restart moviebuff moviebuff-worker
```

- **Restart both services.** The worker holds its own copy of the code; leaving
  it on the previous release is how a new activity type ends up unhandled.
- **`collectstatic` plus the restart are what invalidate the app's cache.** The
  service worker names its cache after a digest of the precached files, computed
  once per process when `DEBUG=False`. Collect without restarting and readers
  keep the old shell.
- Then: `journalctl -u moviebuff -u moviebuff-worker --since '5 min ago' -p err`.

There is **no automatic database backup**. Add one before you rely on the
instance.

## 7. The Jellyfin plugin repository

MovieBuff serves its own Jellyfin plugin at `/jellyfin/manifest.json`, which is
the address an administrator adds to their media server. What it serves is a
build artefact: `jellyfin-plugin/dist/` is not in the repository — a compiled
assembly does not belong in git — so **a `git pull` never brings it and the
address answers `404` until the archives are put there**, while the Connections
panel goes on inviting people to add it.

Build once, publish everywhere. The manifest's download addresses are rewritten
to whichever host answered, so the same archive serves a staging server and
production without being rebuilt:

```bash
python3 jellyfin-plugin/package.py --base https://<host>/jellyfin --notes "…"
tar cz -C jellyfin-plugin/dist . | ssh <server> \
    'tar xz -C /home/moviebuff/moviebuff/jellyfin-plugin/dist'
```

Copy the whole directory, not only the newest zip: a manifest holds every
version so that a server too old for the current ABI still finds one it can
load. Then check that the sum a Jellyfin will verify matches the file it will
download:

```bash
curl -s https://<host>/jellyfin/manifest.json | head -c 400
curl -s https://<host>/jellyfin/MovieBuff_<version>.zip | md5sum
```

## 8. Maintenance

Nothing is scheduled out of the box — there is no beat schedule in the project.
Remote profiles and posts are refreshed when someone opens the page, and a
followed account's outbox is re-read at most once every six hours on the same
trigger. On a quiet instance stale copies simply stay stale, which is harmless
but worth knowing before going looking for a bug. To refresh them on a timer of
your own:

```bash
venv/bin/python manage.py refresh_remote_batch --limit 100 --hard-ttl-days 30
```

The release calendar is the one thing this really costs. Its whole subject is a
date on a title nobody has opened — a film on a watchlist since March, an
episode three weeks out — and nothing else in the catalogue is ever fetched
except by somebody opening its page. Opening the calendar queues a small pass
behind the reader, capped and rate-limited, which fills a shelf in over days.
A timer is what fills it in an evening:

```bash
venv/bin/python manage.py warm_calendar --limit 200
```

One TMDB request per film and up to three per series, stamped as it goes, so an
interrupted run carries on rather than starting over. `--dry-run` says what is
due and asks TMDB nothing; `--user alice` walks one member's shelves.

One repair is worth knowing about on a server old enough to need it. A note an
import wrote is served but not delivered — a decade of viewings announced at
once is flooding — and the rule used to catch the `Delete` withdrawing such a
note as well. Nothing here shows it: the shelf is empty on this server while the
note goes on standing on every server that walked the outbox, and no later
activity will ever contradict it.

```bash
venv/bin/python manage.py resend_withdrawals
venv/bin/python manage.py resend_withdrawals --send
```

The first prints what it found and posts nothing, which is the whole default:
these deliver activities that may be months old. `--send` hands each one back to
the fanout. Running it again finds nothing — a withdrawal that reached somebody
has a delivery row, and a row with deliveries is not one this looks for — so a
repeat is a no-op rather than a second copy. `--actor alice` narrows it to one
member, `--limit` caps the pass.

## 9. Migrating an existing SQLite database to PostgreSQL

Only for an installation that already ran on SQLite. Point `DATABASE_URL` at
PostgreSQL, apply the migrations there, then transfer:

```bash
venv/bin/python manage.py migrate
venv/bin/python manage.py migrate_sqlite_to_postgres
```

The second command applies any pending migration on the SQLite side first, then
copies the rows across, declaring the `sqlite_source` alias for the length of its
own run — that alias is not in the settings and cannot be used from anywhere
else. It ends by renaming `db.sqlite3` to `db.bak` and printing `Backup at …`.
That rename is not decorative: it is exactly what the start-up check looks for
next. As long as `db.sqlite3` exists, or `db.bak` is missing, the project refuses
to start on PostgreSQL. Do not delete `db.bak`.
