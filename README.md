# MovieBuff

MovieBuff is a Django-based web application that allows users to manage their movie watchlists, track watched movies, and share reviews with other users. It integrates with ActivityPub for federated social features, enabling users to follow each other and share activities across different servers.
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

1. Copiez `env/.env.dev` ou `env/.env.prod` vers `.env` à la racine du projet.
2. La variable `DJANGO_ENV` choisit le contexte (`development` ou `production`). Elle active notamment le mode `DEBUG` hors production.
3. Démarrage :
   - Développement : `python manage.py runserver`
   - Production : `gunicorn moviebuff.wsgi`

