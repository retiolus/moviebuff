# Setting Up a MovieBuff Server

The steps below cover both a **development** environment and a full **production** installation using **Gunicorn** and **NGINX**.

---

## 1. Prerequisites

- **System**: Ubuntu/Debian or equivalent
- **System packages**:
  ```bash
  sudo apt update
  sudo apt install python3 python3-venv python3-pip git nginx
  ```
- (Optional) External database (PostgreSQL, etc.). MovieBuff uses SQLite by default.

## 2. Clone the repository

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
- `TMDB_API_KEY`
- ActivityPub variables (`ACTIVITYPUB_DOMAIN` …)
- Database parameters if not using SQLite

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

## 5. Prepare the database and static files

```bash
python manage.py migrate
python manage.py collectstatic  # especially in production
```

(`collectstatic` is optional in development.)

## 6. Run in development

```bash
python manage.py runserver
```

Then visit http://localhost:8000. Development mode enables `DEBUG=True` in `.env`.

## 7. Run in production with Gunicorn

### 7.1 Systemd service

Create `/etc/systemd/system/moviebuff.service`:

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

### 7.2 NGINX configuration

Create `/etc/nginx/sites-available/moviebuff`:

```nginx
server {
    listen 80;
    server_name example.com;

    location /static/ {
        alias /home/moviebuff/moviebuff/static/;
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

### 7.3 HTTPS (optional but recommended)

```bash
sudo apt install certbot python3-certbot-nginx
sudo certbot --nginx -d example.com
```

## 8. Recommended firewall (UFW)

```bash
sudo ufw allow 'Nginx Full'
sudo ufw allow OpenSSH
sudo ufw enable
```

## 9. Checks

- `sudo systemctl status moviebuff`: Gunicorn should be `active (running)`
- `sudo systemctl status nginx`: NGINX should be `active (running)`
- Visit `https://example.com` (or the configured domain).

