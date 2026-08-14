# Setting Up a MovieBuff Server

The steps below cover both a **development** environment and a full **production** installation using **Gunicorn** and **NGINX**.

---

## 1. Prerequisites

- **System**: Ubuntu/Debian or equivalent
- **Dedicated user**: create a non-root account to own the code and run the
  MovieBuff service. The examples below use a `moviebuff` user with a home
  directory and login shell so you can switch to it for setup:
  ```bash
  sudo adduser --system --group \
      --home /home/moviebuff --shell /bin/bash moviebuff
  sudo su - moviebuff   # run subsequent commands as this user
  ```
- **System packages**:
  ```bash
  sudo apt update
  sudo apt install python3 python3-venv python3-pip git nginx gettext
  ```
  `gettext` provides `msgfmt`, which `compilemessages` needs. Without it the
  French catalogue is never compiled and the interface silently falls back to
  English, with no error anywhere.
- **Redis server** (required for Celery):
  ```bash
  sudo apt install redis-server           # Debian/Ubuntu
  # optional: secure with a password
  sudo sed -i "s/^# requirepass .*/requirepass <votre_mot_de_passe>/" /etc/redis/redis.conf
  sudo systemctl restart redis
  ```
- (Optional) External database (PostgreSQL, etc.). MovieBuff uses SQLite by default.

### Installing PostgreSQL on Debian 13

If you prefer PostgreSQL over the default SQLite, install and configure it:

```bash
sudo apt update && sudo apt install postgresql postgresql-contrib
sudo -u postgres createuser --pwprompt moviebuff
sudo -u postgres createdb -O moviebuff moviebuff
```

Verify that the PostgreSQL service is running:

```bash
sudo systemctl status postgresql
```

Set `DATABASE_URL` in `.env` to connect to this database (see [`env/.env.example`](../env/.env.example)):

```env
DATABASE_URL=postgresql://moviebuff:your_password@localhost:5432/moviebuff
```

Optionally allow remote connections by editing `/etc/postgresql/*/main/postgresql.conf` (set `listen_addresses='*'`) and `/etc/postgresql/*/main/pg_hba.conf` to add a host entry. Enable PostgreSQL at boot and restart the service:

```bash
sudo systemctl enable postgresql
sudo systemctl restart postgresql
```

## 2. Clone the repository

Run the commands below as the `moviebuff` user created above:

```bash
git clone https://example.com/moviebuff.git
cd moviebuff
```

## 3. Python environment

```bash
python3 -m venv venv
source venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
```

## 4. Environment files

Example files are located in `env/` (see `env/.env.example` for variable descriptions).

```bash
cp env/.env.dev .env      # for development
# or
cp env/.env.prod .env     # for production
```

Two lines in those templates are worth knowing about before you copy one:

- `DEBUG` is **inert**. It is derived from `DJANGO_ENV` (`production` means
  `DEBUG=False`) and never read from the environment, so editing it changes
  nothing. `DJANGO_ENV` is the switch.
- `env/.env.prod` sets `AUTO_FETCH_ASSETS=False`, which turns
  `fetch_frontend_assets` into a no-op that prints `AUTO_FETCH_ASSETS is
  disabled` and exits. That is deliberate — a production box should not reach
  a CDN on its own — but it means you must fetch the vendored files with the
  setting temporarily on, or copy `static/vendor/` from elsewhere. Without
  them, every page loads unstyled.

Edit `.env` to set:

- `SECRET_KEY`
- `ALLOWED_HOSTS`
- `CSRF_TRUSTED_ORIGINS`
- `STATIC_ROOT` (absolute path where `collectstatic` outputs files, e.g. `/home/moviebuff/moviebuff/staticfiles`)
- `TMDB_API_KEY`
- ActivityPub variables (`ACTIVITYPUB_DOMAIN` …)
- Database parameters if not using SQLite
- `CELERY_BROKER_URL` (required) and `CELERY_RESULT_BACKEND` (optional)

> **Note**
> Choose `ACTIVITYPUB_DOMAIN` before the first account is created and do not
> change it afterwards. An actor's id is its address on the network: remote
> servers have stored the old one, their followers point at it, and every
> activity already published references it. `fedi.utils_actor.canonicalize_local_actor`
> rewrites the local rows to the new domain — it runs by itself whenever an
> actor is touched, and there is no command to run it in bulk — but nothing can
> tell other servers to follow the move. Expect to lose the existing
> relationships.

### ActivityPub keys

MovieBuff automatically creates the per-user key pair required by
[ActivityPub §3.1 Actor Objects](activitypub/activitypub.html#actor-objects)
when federation is enabled for an account, so no extra step is needed for
typical deployments.

If you enable signed fetches (`FEDI_SIGNED_FETCH_ENABLED=True`), you must
provide a server-wide RSA key pair. Generate one and populate the
`FEDI_SIGNED_FETCH_KEY_ID` and `FEDI_SIGNED_FETCH_PRIVATE_KEY` variables:

```bash
openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:2048 -out fetch_private.pem
openssl rsa -in fetch_private.pem -pubout -out fetch_public.pem
```

Set `FEDI_SIGNED_FETCH_PRIVATE_KEY` to the contents of `fetch_private.pem`
and publish `fetch_public.pem` at the URL referenced by
`FEDI_SIGNED_FETCH_KEY_ID`.

## 5. Broker Redis (obligatoire)

MovieBuff utilise Redis comme courtier Celery et ne démarre pas sans
`CELERY_BROKER_URL`.

- Sans mot de passe : `redis://localhost:6379/0`
- Avec mot de passe : `redis://:<password>@localhost:6379/0`

Lancez le worker :

```bash
celery -A moviebuff worker -l info
```

> Cette configuration est propre à MovieBuff : ni ActivityPub ni WebFinger ne la couvrent.

## 6. Prepare the database, admin account, and static files

Ensure the directory specified by `STATIC_ROOT` exists before collecting assets.

```bash
python manage.py migrate
python manage.py createsuperuser  # create initial admin user
AUTO_FETCH_ASSETS=True python manage.py fetch_frontend_assets  # download vendor assets
python manage.py collectstatic  # especially in production
python manage.py compilemessages  # build the French catalogue
```

Run `migrate` **first**. On PostgreSQL the project refuses to start until the
database has been prepared: `moviebuff/apps.py` looks for a `db.bak` sentinel
in the project root at every start-up, and raises `ImproperlyConfigured` when
it is missing — the check exempts itself only for `migrate` and
`migrate_sqlite_to_postgres`. On an installation that never had SQLite, create
the sentinel once:

```bash
touch db.bak
```

`fetch_frontend_assets` downloads Bootstrap, Bootstrap Icons and htmx into
`static/vendor/` so `collectstatic` can include them. Each file is checked
against a pinned SHA-256 and the command refuses a mismatch, so nothing reaches
the site from a CDN at runtime and a tampered download fails loudly.

`compilemessages` turns `locale/fr/LC_MESSAGES/django.po` into the `.mo` the
translation machinery actually reads. The `.mo` files are not in the repository,
so this has to run on every machine — skip it and the French interface quietly
serves English. Adding a language, or a string to translate, is a separate
workflow: see [translations.md](translations.md).

(`collectstatic` is optional in development.)

## 7. Run in development

Use two terminals to start the worker and server:

```bash
# Terminal 1 : worker
celery -A moviebuff worker -l info
# Terminal 2 : Django server
python manage.py runserver
```

Then visit http://localhost:8000. Development mode enables `DEBUG=True` in `.env`.

(Optional) monitor tasks with Flower on http://localhost:5555:

```bash
celery -A moviebuff flower
```

## 8. Run in production with Gunicorn

### 8.1 Systemd service

The Gunicorn service runs under the `moviebuff` user created earlier and assumes
the code lives in `/home/moviebuff/moviebuff`. Create
`/etc/systemd/system/moviebuff.service`:

```ini
[Unit]
Description=Gunicorn daemon for MovieBuff
After=network.target

[Service]
# systemd only treats '#' as a comment at the start of a line, so never put a
# trailing note after a value: it becomes part of the value.
User=moviebuff
Group=www-data
WorkingDirectory=/home/moviebuff/moviebuff
Environment="DJANGO_SETTINGS_MODULE=moviebuff.settings"
ExecStart=/home/moviebuff/moviebuff/venv/bin/gunicorn \
  moviebuff.wsgi:application \
  --bind 127.0.0.1:8000 \
  --workers 3

[Install]
WantedBy=multi-user.target
```

Then enable it:

```bash
sudo systemctl daemon-reload
sudo systemctl start moviebuff
sudo systemctl enable moviebuff
```

### 8.2 NGINX configuration

Create `/etc/nginx/sites-available/moviebuff`:

```nginx
server {
    listen 80;
    server_name example.com;

    location /static/ {
        alias /home/moviebuff/moviebuff/staticfiles/;
    }

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

Enable the site:

```bash
sudo ln -s /etc/nginx/sites-available/moviebuff /etc/nginx/sites-enabled/
sudo nginx -t
sudo systemctl restart nginx
```

### 8.3 HTTPS with Let's Encrypt (required in production)

Not a hardening step you can postpone. With `DJANGO_ENV=production` Django sets
`SESSION_COOKIE_SECURE` and `CSRF_COOKIE_SECURE`, so a browser refuses to send
those cookies over plain HTTP and **nobody can sign in**. Federation needs it
too: `ACTIVITYPUB_DOMAIN` must be an `https` URL or the settings module raises
at import, and remote servers dereference actors and notes over TLS. The
server block above listens on port 80 only so that Certbot can complete the
challenge; it is not a state to leave the site in.

Install Certbot and obtain a TLS certificate:

```bash
sudo apt install certbot python3-certbot-nginx
sudo certbot --nginx -d example.com -d www.example.com
```

Certbot automatically:

- edits the NGINX configuration to serve the certificate;
- installs a `certbot.timer` systemd unit to renew certificates twice a day;
- reloads NGINX after successful renewal.

You can verify the timer and perform a dry-run renewal:

```bash
systemctl status certbot.timer
sudo certbot renew --dry-run
```

If using a web server other than NGINX, replace the plugin or use the
`--webroot` method and add a post-renewal hook to reload the server:

```bash
sudo certbot certonly --webroot -w /var/www/html -d example.com
echo "systemctl reload nginx" | sudo tee /etc/letsencrypt/renewal-hooks/deploy/reload-nginx.sh
sudo chmod +x /etc/letsencrypt/renewal-hooks/deploy/reload-nginx.sh
```

### 8.4 Celery worker service

Create `/etc/systemd/system/moviebuff-worker.service`:

```ini
[Unit]
Description=MovieBuff Celery worker
After=network.target redis-server.service
Requires=redis-server.service

[Service]
User=moviebuff
WorkingDirectory=/home/moviebuff/moviebuff
Environment="DJANGO_SETTINGS_MODULE=moviebuff.settings"
ExecStart=/home/moviebuff/moviebuff/venv/bin/celery -A moviebuff worker -l info
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

Enable it:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now moviebuff-worker
```

### 8.5 Monitoring (optional)

To inspect tasks, run Flower:

```bash
celery -A moviebuff flower
```

It exposes http://localhost:5555.

> This setup is specific to MovieBuff: neither ActivityPub nor WebFinger covers it.
## 9. Recommended firewall (UFW)

```bash
sudo ufw allow 'Nginx Full'
sudo ufw allow OpenSSH
sudo ufw enable
```

## 10. Checks

- `sudo systemctl status moviebuff`: Gunicorn should be `active (running)`
- `sudo systemctl status moviebuff-worker`: the Celery worker should be
  `active (running)`. **This one is not optional.** Every outgoing activity
  goes through it — a follow request, an unfollow, the read of a followed
  account's outbox, every delivery to a remote inbox, and every inbound
  activity after its signature is checked. With the worker stopped the site
  still serves pages and federation stops dead, silently: rows pile up in
  `fedi_fedidelivery` and `fedi_fediinboxactivity` and nothing is logged as an
  error.
- `sudo systemctl status nginx`: NGINX should be `active (running)`
- Visit `https://example.com` (or the configured domain).
- `curl -s https://example.com/nodeinfo/2.0 | head -c 200` should return JSON
  naming `MovieBuff`.
- `curl -so /dev/null -w '%{http_code}\n' https://example.com/manifest.webmanifest`
  should return `200`, otherwise the app will not offer to install.

## 11. Recurring maintenance

Nothing is scheduled out of the box: there is no Celery beat schedule in the
project, so if you want either of these to run periodically, add a cron entry
or a systemd timer yourself.

```bash
# Re-read remote actors and notes that have gone stale
venv/bin/python manage.py refresh_remote_batch --limit 100 --hard-ttl-days 30
```

Remote profiles and posts are otherwise refreshed only when someone opens the
page, and a followed account's outbox is re-read at most once every six hours
on the same trigger. On a quiet instance, stale copies simply stay stale, which
is harmless but worth knowing before you go looking for a bug.

There is also **no automatic database backup**. Add one before you rely on the
instance.

## 12. Updating a running server

Run every step, in this order, as the user that owns the code. Skipping one is
the usual cause of a deployment that "worked" but behaves oddly.

```bash
cd /home/moviebuff/moviebuff
git pull <remote> main                      # the remote the server tracks
venv/bin/pip install -r requirements.txt    # dependencies may have moved
venv/bin/python manage.py migrate --noinput
venv/bin/python manage.py fetch_frontend_assets
venv/bin/python manage.py collectstatic --noinput
venv/bin/python manage.py compilemessages
sudo systemctl restart moviebuff moviebuff-worker
```

Before the first migration of a release, take a dump — there is no automatic
backup:

```bash
sudo -u postgres pg_dump moviebuff | gzip > /root/moviebuff-db-$(date +%Y%m%d-%H%M%S).sql.gz
```

Worth knowing:

- **Restart both services.** The worker holds its own copy of the code; leaving
  it on the previous release is how a new activity type ends up unhandled.
- **`collectstatic` and the restart are what invalidate the app's cache.** The
  service worker names its cache after a digest of the precached files,
  computed once per process when `DEBUG=False`. Collect without restarting and
  readers keep the old shell.
- Check afterwards: `journalctl -u moviebuff -u moviebuff-worker --since '5 min ago' -p err`.

> This procedure is specific to MovieBuff: neither ActivityPub nor WebFinger
> covers it.

