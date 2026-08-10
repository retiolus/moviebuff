# MovieBuff

MovieBuff is a Django-based web application that allows users to manage their movie watchlists, track watched movies, and share reviews with other users. It integrates with ActivityPub for federated social features, enabling users to follow each other and share activities across different servers.
## Installation

1. (Optional) create and activate a virtual environment.
2. Install dependencies:

   ```bash
   pip install -r requirements.txt
   ```

   To run the test suite, install the development dependencies instead:

   ```bash
   pip install -r requirements-dev.txt
   ```

## ActivityPub Interoperability

MovieBuff exposes ActivityPub collections for the [Outbox](docs/activitypub/activitypub.html#outbox), [Inbox](docs/activitypub/activitypub.html#inbox) and [Followers collection](docs/activitypub/activitypub.html#followers-collection) as defined in ActivityPub §5.1–§5.3. These endpoints allow federated servers to deliver and retrieve activities.

### ActivityStreams examples

**Watched**

```json
{
  "@context": "https://www.w3.org/ns/activitystreams",
  "type": "Watched",
  "actor": "https://moviebuff.example/@alice",
  "object": "https://moviebuff.example/movies/123",
  "to": ["https://www.w3.org/ns/activitystreams#Public"]
}
```

**AddedToWatchList**

```json
{
  "@context": "https://www.w3.org/ns/activitystreams",
  "type": "AddedToWatchList",
  "actor": "https://moviebuff.example/@alice",
  "object": "https://moviebuff.example/movies/456",
  "to": ["https://www.w3.org/ns/activitystreams#Public"]
}
```

### Follow and subscribed timeline

Following a remote actor sends a `Follow` activity and awaits an `Accept`. Once accepted, MovieBuff pulls public and followers-only notes from that actor's Outbox into the "subscribed" timeline, ordered by creation time and deduplicated by object identifier.

## Installable web app

Every page advertises a web app manifest and registers a service worker, so MovieBuff installs from the browser and opens full screen from the home screen of a phone. Three endpoints serve it:

- `GET /manifest.webmanifest` — name, colours, icons, screenshots and the shortcuts to search, dashboard and local timeline, in the language of the request.
- `GET /sw.js` — the worker, rendered from the running configuration and served with `Service-Worker-Allowed: /` so that it controls the whole site.
- `GET /offline/` — what a reader sees when they ask for a page they never opened and have no connection.

The worker precaches the stylesheets, scripts and icons under a cache name stamped with a digest of those files, so a deployment invalidates it by itself. Visited pages and remote posters are kept as they are read; private pages (`/admin/`, sign-in, sign-out, settings) never are, and the page cache is emptied whenever someone signs in or out. A new release is announced to open tabs, which reload on demand rather than under the reader's feet.

Icons, favicons and the iOS launch images all come from one description of the mark:

```bash
python manage.py generate_pwa_icons
```

That command needs Pillow, which is in `requirements-dev.txt`; its output is committed, so a deployment only runs `collectstatic`. The two screenshots the manifest offers to the install dialog are captures of the running site and are replaced by hand when the interface changes.

## Configuration via .env

1. Copy `env/.env.example` to `.env` at the project root and edit the values.
2. Set `DATABASE_URL` to configure the database connection:

   - SQLite (default): `DATABASE_URL=sqlite:///db.sqlite3`
   - PostgreSQL: `DATABASE_URL=postgresql://user:password@localhost:5432/moviebuff`

   See [Installing PostgreSQL on Debian 13](docs/deployment.md#installing-postgresql-on-debian-13) for setup instructions.

3. The `DJANGO_ENV` variable selects the context (`development` or `production`) and toggles `DEBUG` outside of production.
4. Start:
   - Development: `python manage.py runserver`
   - Production: `gunicorn moviebuff.wsgi`

## Broker Redis (obligatoire)

MovieBuff utilise Redis comme courtier Celery et refuse de démarrer sans
`CELERY_BROKER_URL`.

- Sans mot de passe : `redis://localhost:6379/0`
- Avec mot de passe : `redis://:<password>@localhost:6379/0`

Lancez le worker Celery :

```bash
celery -A moviebuff worker -l info
```
Pour lancer simultanément le worker et le serveur, ainsi que pour un exemple `systemd` et le monitoring Flower, consultez [docs/deployment.md](docs/deployment.md).

> Cette procédure n'est pas couverte par les spécifications ActivityPub ou WebFinger listées dans `AGENTS.md`.

## Migration SQLite → PostgreSQL

1. Modifiez `DATABASE_URL` dans votre `.env` pour qu'il pointe vers PostgreSQL. L'extrait suivant de `env/.env.example` montre les deux variantes possibles :

   ```env
   # SQLite (par défaut)
   DATABASE_URL=sqlite:///db.sqlite3
   # PostgreSQL
   DATABASE_URL=postgresql://user:password@localhost:5432/moviebuff
   ```

   Vérifiez que les identifiants PostgreSQL dans `.env` sont valides puis appliquez les migrations sur cette nouvelle base :

   ```bash
   python manage.py migrate
   ```

2. Exécutez la commande de migration :

   ```bash
   python manage.py migrate_sqlite_to_postgres
   ```

   Cette commande tente d'appliquer les migrations en attente sur la
   base SQLite avant de transférer les données. En cas d'échec,
   exécutez manuellement `python manage.py migrate --database sqlite_source`
   puis relancez la migration. Elle désactive temporairement la
   vérification de sécurité qui empêche l'exécution du projet si
   `db.sqlite3` est présent lors de l'utilisation de PostgreSQL. Elle
   peut donc être lancée alors que le fichier SQLite existe encore.

3. Après avoir appliqué les migrations, vérifiez que les données ont bien été transférées puis redémarrez le serveur.

> Cette fonctionnalité interne n’est pas couverte par les spécifications ActivityPub ou WebFinger référencées dans `AGENTS.md`.

## Deployment

A step-by-step guide to configure a development or production server
(Gunicorn + NGINX) is available in [docs/deployment.md](docs/deployment.md).

