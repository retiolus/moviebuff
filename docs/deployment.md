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
  sudo apt install python3 python3-venv python3-pip git nginx
  ```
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
> If you change `ACTIVITYPUB_DOMAIN` after accounts were created, you MUST
> run `canonicalize_local_actor` for each local actor so their IDs and inbox
> URLs are updated.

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

> Cette configuration n'est pas couverte par les spécifications ActivityPub ou WebFinger listées dans `AGENTS.md`.

## 6. Prepare the database, admin account, and static files

Ensure the directory specified by `STATIC_ROOT` exists before collecting assets.

```bash
python manage.py migrate
python manage.py createsuperuser  # create initial admin user
python manage.py fetch_frontend_assets  # download vendor assets
python manage.py collectstatic  # especially in production
```

`fetch_frontend_assets` retrieves third-party frontend libraries (e.g., Bootstrap)
into `static/vendor/` so `collectstatic` can include them.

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
User=moviebuff                 # non-root user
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

### 8.3 HTTPS with Let's Encrypt (optional but recommended)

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

> This setup is not covered by the ActivityPub or WebFinger specs listed in `AGENTS.md`.
## 9. Recommended firewall (UFW)

```bash
sudo ufw allow 'Nginx Full'
sudo ufw allow OpenSSH
sudo ufw enable
```

## 10. Checks

- `sudo systemctl status moviebuff`: Gunicorn should be `active (running)`
- `sudo systemctl status nginx`: NGINX should be `active (running)`
- Visit `https://example.com` (or the configured domain).

