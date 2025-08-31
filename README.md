# MovieBuff

MovieBuff is a Django-based web application that allows users to manage their movie watchlists, track watched movies, and share reviews with other users. It integrates with ActivityPub for federated social features, enabling users to follow each other and share activities across different servers.
## Installation

1. (Optional) create and activate a virtual environment.
2. Install dependencies:

   ```bash
   pip install -r requirements.txt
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

## Configuration via .env

1. Copy `env/.env.dev` or `env/.env.prod` to `.env` at the project root.
2. See `env/.env.example` for an explanation of each variable.
3. The `DJANGO_ENV` variable selects the context (`development` or `production`) and toggles `DEBUG` outside of production.
4. Set `DATABASE_URL` to configure the database connection. Example for PostgreSQL:

   ```bash
   DATABASE_URL=postgresql://user:password@localhost:5432/moviebuff
   ```

   When not set, MovieBuff uses a local SQLite database.
5. Start:
   - Development: `python manage.py runserver`
   - Production: `gunicorn moviebuff.wsgi`

## Deployment

A step-by-step guide to configure a development or production server
(Gunicorn + NGINX) is available in [docs/deployment.md](docs/deployment.md).

