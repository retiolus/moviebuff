# Running a MovieBuff server

What follows is what is specific to MovieBuff. Installing NGINX, obtaining a
certificate and configuring a firewall are the same here as for any other Django
site, and are not repeated.

## 1. What you need

- Debian 12 or Ubuntu 24.04 or later (Python 3.11 or later), and a dedicated
  system user owning the code (`moviebuff`, home `/home/moviebuff`, in the
  examples below).
- `gettext` — `compilemessages` needs `msgfmt`. Without it the French catalogue
  is never built and the interface silently serves English, with no error.
- **Redis**, which is not optional: MovieBuff refuses to start without
  `CELERY_BROKER_URL`.
- **PostgreSQL**, the only database MovieBuff runs on.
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
cp env/.env.prod .env
```

Set at least `SECRET_KEY`, `ALLOWED_HOSTS`, `CSRF_TRUSTED_ORIGINS`,
`STATIC_ROOT`, `TMDB_API_KEY`, `DOMAIN_NAME`, `ACTIVITYPUB_DOMAIN`,
`DATABASE_URL` and `CELERY_BROKER_URL`; production refuses to start if either
of the last two is missing, rather than fall back to no broker. `DATABASE_URL`
names a PostgreSQL database everywhere, and nothing starts without it.
`env/.env.example` describes every variable. `env/.env.dev` is for a
development machine and carries no `CELERY_BROKER_URL`: add one before running
anything but the tests from it.

```env
DATABASE_URL=postgresql://moviebuff:password@localhost:5432/moviebuff
CELERY_BROKER_URL=redis://localhost:6379/0
```

With a Redis password, `redis://:<password>@localhost:6379/0`. Keep comments on
lines of their own: on a value line, everything after `=` is the value.

Three things surprise people:

- **`DEBUG` is inert.** It is derived from `DJANGO_ENV` (`production` means
  `False`) and never read from the environment. `DJANGO_ENV` is the switch.
- **`env/.env.prod` sets `AUTO_FETCH_ASSETS=False`**, which stops `runserver`
  from fetching the vendored files on its own — a production box should not
  reach a CDN unasked. `fetch_frontend_assets` still fetches them when it is run,
  as §3 and §6 do; without them every page loads unstyled.
- **`ACTIVITYPUB_DOMAIN` is chosen once**, before the first account exists. An
  actor's id is its address on the network: remote servers have stored the old
  one, their followers point at it, and every activity already published
  references it. Local rows are rewritten as actors are touched; nothing can
  tell other servers to follow the move. Changing it costs the existing
  relationships.

The steps above keep everything in one git checkout. Where the code directory
is instead replaced on every upgrade, whatever git does not carry has to live
outside it or be rebuilt each time:

- **the virtualenv**, created elsewhere, with every `venv/bin/…` below pointing
  at it — or rebuilt from `requirements.txt` at each upgrade;
- **`STATIC_ROOT`**, as an absolute path the proxy can keep pointing at: a
  relative one, like the `staticfiles` of `env/.env.prod`, follows the working
  directory, and `collectstatic` refills it either way;
- **the file cache** production writes (`CACHE_DIR`, by default `cache/`),
  **the Jellyfin plugin repository** (`JELLYFIN_PLUGIN_DIR`, see §7) and
  **the archives members ask for** (`EXPORT_DIR`, see §8);
- **beat's schedule file** (`-s`, see §4);
- **`.env`**, which is read from the code directory only. Variables already in
  the environment win over it, so systemd's `EnvironmentFile=` can carry them
  for the services; a command run by hand still needs them, from a `.env`
  written back into the new directory or a link to the real file.

What is rebuilt anyway: `static/vendor/` (`fetch_frontend_assets`, which needs
the CDN at each upgrade), the compiled catalogues (`compilemessages`) and the
files `collectstatic` puts in `STATIC_ROOT`.

Signing keys are created on their own: one per account, and one for the
server's own actor (`/actor`), which signs every fetch made for nobody in
particular. `FEDI_SIGNED_FETCH_ENABLED=False` stops signing fetches altogether;
`FEDI_SIGNED_FETCH_KEY_ID`, `FEDI_SIGNED_FETCH_PRIVATE_KEY` and
`FEDI_SIGNED_FETCH_HOSTS` are no longer read and can go from `.env`. An `.env`
written from an older template still says `FEDI_SIGNED_FETCH_ENABLED=False`:
remove the line. No account may be called after the server's own domain, which
is the name its actor answers to in WebFinger.

E-mail is optional. With `EMAIL_HOST` set, the server writes through that mail
server, out of band from the Celery worker: the link that confirms a new
account's address, the answer to a sign-up, and the receipt and the answer to a
notice sent from `/about/report/`. With it empty nothing is sent, the log says
`mail.not_configured`, the same words are read at the notice's private link and
at the sign-in page, and sign-ups ask for no confirmation. One address is sent
three confirmation links an hour and ten a day at most, however many sign-ups
name it.
Use port 587 with `EMAIL_USE_TLS=True`, or 465 with `EMAIL_USE_SSL=True` and
`EMAIL_USE_TLS=False`; the server refuses to start with both on. The sender is
`DEFAULT_FROM_EMAIL`, by default `noreply@` the host of `ACTIVITYPUB_DOMAIN`:
give it an address the mail server is allowed to send as, with SPF and DKIM for
that domain, or messages land in spam. A message the mail server does not take
is tried four times over about an hour, then dropped with `mail.failed` in the
log, which never holds the address.

`DEV_SERVER_NOTICE=True` puts a warning on the landing page: the server runs
the latest development code and its data may be reset at any time. Leave it
unset on a server people rely on; it is off by default.

## 3. Prepare the database and the assets

```bash
venv/bin/python manage.py migrate
venv/bin/python manage.py createsuperuser
venv/bin/python manage.py fetch_frontend_assets
venv/bin/python manage.py collectstatic --noinput
venv/bin/python manage.py compilemessages --ignore=venv
```

Run `migrate` **first**: `createsuperuser` needs its tables.

`fetch_frontend_assets` downloads Bootstrap, Bootstrap Icons and htmx into
`static/vendor/`, each checked against a pinned SHA-256, so nothing reaches the
site from a CDN at runtime and a tampered download fails loudly.

`compilemessages` has to run on every machine: the `.mo` files are not in the
repository, only the `.po`. It walks every `locale/` under the working
directory, so `--ignore=venv` keeps it out of the virtualenv's own packages.
Adding or changing a translated string is a separate workflow — see
[translations.md](translations.md).

## 4. Run it

Development needs two processes:

```bash
celery -A moviebuff worker -l info
python manage.py runserver
```

Production runs the same two under systemd — `moviebuff.service` calling
`venv/bin/gunicorn moviebuff.wsgi:application --bind 127.0.0.1:8000 --workers 3`,
and `moviebuff-worker.service` calling `venv/bin/celery -A moviebuff worker -l
info` with `After=redis-server.service` — and a timer beside them, below. All run
as the `moviebuff` user with `WorkingDirectory=/home/moviebuff/moviebuff`.

**The worker is not optional.** Every outgoing activity leaves through it —
follow requests, unfollows, the read of a followed account's outbox, every
delivery to a remote inbox — and every inbound activity is processed there once
its signature is verified. Stop it and the site keeps serving pages while
federation stops dead, without an error anywhere: rows pile up in
`fedi_fedidelivery` and `fedi_fediinboxactivity` and nothing is logged.

**Run `celery beat` too.** Nine things here are on a clock rather than on a
trigger, and one of them is the only thing standing behind an actor deletion:

```bash
venv/bin/celery -A moviebuff beat -l info -s /home/moviebuff/celerybeat-schedule
```

Either as a third unit — `moviebuff-beat.service`, same user and working
directory, `After=redis-server.service` — or, on a single-node install, by adding
`-B -s /home/moviebuff/celerybeat-schedule` to the worker's command line and
running no extra unit. Exactly one beat may run at a time: two of them tick the
same schedule twice. Keep the `-s`, and keep its file out of a code directory
that is replaced: without it beat writes `celerybeat-schedule` into the working
directory. A beat that starts without its file starts each interval's clock
again, so one that loses it at every restart, on a server restarted more often
than its longest interval, never runs that entry.

What it carries is the sweep in `fedi.tasks.sweep_farewells`, every ten minutes;
every hour, at 37 minutes past, `users.tasks.expire_unanswered_sign_ups`, which
drops the sign-ups whose link ran out a day ago, those no moderator answered in
thirty days, and those turned down thirty days ago; and every night at 04:37 (`TIME_ZONE`)
`moviebuff.tasks.warm_calendar`, the release calendar's pass over 200 titles
(§8); at 04:53 `moderation.tasks.anonymise_old_moderation_log`, which strips
by whom and to whom from moderation log lines older than three years; at 05:07
`moviebuff.tasks.clear_expired_sessions`, Django's `clearsessions`; at 05:13
`moderation.tasks.age_old_reports`, which deletes the copies of reported posts
six months after their report was closed and, three years after, who sent it,
whom it was about and what was said; and every
hour `users.tasks.forget_wrong_codes`, which deletes wrong two-step codes older
than a day, and `moviebuff.tasks.forget_expired_cache_entries`, which deletes the
file cache's expired entries, the per-address counters among them; and every 30
seconds `lists.tasks.publish_quiet_lists`, which publishes each list that has
been still for 50 seconds since it changed: without beat, no list is published;
and every minute `fedi.tasks.read_peer_lists`, which hands a worker each list of
another server's whose titles are owed: without beat, such a list is kept with
none of the titles it names by reference, and none matched to a film or series.
The **Health** tab of `/moderation/` (the `view_devops` permission) shows whether
beat and the workers are keeping up. It reads the length of each queue straight
from the broker with `LLEN` when `CELERY_BROKER_URL` is a Redis address (one
second at most, and "unknown" for any other broker or one that does not answer), and
learns when each task above last ran from the worker itself: every finished run
is written to the cache under `health:task:<task name>`, with no expiry. A cleared
cache, or a new `CACHE_DIR`, therefore loses that history until each task runs again,
and a task is only called overdue once it has been seen to run.
When a member is erased, the `Delete` that tells other servers is signed in
advance and queued once, because the key that signs it is destroyed with the
account — and a queued task is a message a broker can lose. Without beat, a
restart at the wrong moment leaves a signed farewell in `fedi_fedifarewell` that
nothing will ever send and nothing will ever clear: the peer goes on showing the
posts of somebody who asked to be forgotten. Whether anything is ticking shows
in the admin under **Fedi farewells**: on a healthy server that list is empty or
nearly so, and a row still there an hour after it was written means it is not.

An account is erased from the admin (**Users**, delete) or, from a shell, with
`users.services.erase_account(user)` — never a bare `user.delete()`: the service
holds the member's lists still first, so a list the sweep publishes during the
erasure cannot make the database refuse it and roll the whole erasure back.

**Give reads from other servers a worker of their own.** One worker can run
everything, and a development machine or a small server may leave it at that. But
reading a peer's lists, outbox, conversations and posts is set off by what peers
publish and strangers open, and takes as long as that peer makes it take: on the
worker the inbox and the deliveries wait for, enough hostile sites hold every process
in turn, however each is bounded. A second worker takes those reads off it.

The tasks are named in `moviebuff.celery.PEER_READS`; they go to the queue
`CELERY_PEER_READS_QUEUE` names. Unset, the default, they stay on the default queue,
so a server with no second worker keeps reading. **Set it only once the worker is
running**: messages sent to a queue nobody consumes wait there, and nothing says so.
The unit, `moviebuff-peer-reads.service`, one process, which is another Django's worth
of memory (`%%h` is systemd's way of handing Celery its `%h`):

```ini
[Unit]
Description=MovieBuff worker for reads from other servers
After=redis-server.service

[Service]
User=moviebuff
WorkingDirectory=/home/moviebuff/moviebuff
ExecStart=/home/moviebuff/moviebuff/venv/bin/celery -A moviebuff worker -l info --concurrency 1 --prefetch-multiplier 1 -Q peer-reads -n peer-reads@%%h
Restart=on-failure
KillMode=mixed
TimeoutStopSec=60

[Install]
WantedBy=multi-user.target
```

`KillMode=mixed` and `TimeoutStopSec=60`, as on `moviebuff-worker`: a stop lets the
read under way finish, for a minute at most, instead of killing it mid-read.

No `-B` on it, even where the main worker has it: one beat only. In this order, on
a server already running the release that brings the setting:

```bash
sudo systemctl enable --now moviebuff-peer-reads
venv/bin/celery -A moviebuff inspect active_queues   # peer-reads@… on peer-reads, celery@… on celery
echo 'CELERY_PEER_READS_QUEUE=peer-reads' >> .env
sudo systemctl restart moviebuff moviebuff-worker moviebuff-peer-reads
sudo systemctl restart moviebuff-beat   # when beat runs as its own unit
```

Those restarted are what send these tasks, beat among them since the sweep of owed
lists is one, and each reads the setting as it starts; a read already queued is run
where it is. To undo it, take the line out and restart the same ones, then leave the
second worker up until
`venv/bin/celery -A moviebuff inspect scheduled` shows nothing on it and
`redis-cli -n 0 llen peer-reads` says 0 (a retry goes back to the queue it came
from), and only then disable it.

What this leaves exposed:

- **Reads wait behind reads.** On one process, an honest server's list, outbox or
  conversation waits behind whatever hostile sites queued first. The sweep that hands
  out list reads waits in the same queue, so it claims no more until those it queued
  have run, and each site gets one read per turn: with lists owed on each of 30 sites
  answering as slowly as they may, 160 seconds a read, a turn lasts about 80 minutes,
  and a list arriving just after a sweep waits for most of one and then its own. A
  site with many lists owed takes a turn each time, for as long as it owes them.
  Simulated, not run on a worker under load: 8 sites of 60 lists, about 20 minutes; 30
  sites of 60, about 2 hours and a quarter. Nothing is lost, it is read late, and the
  backlog is only there. `--concurrency` shortens that wait; it costs memory and takes
  nothing from the inbox.
- **The inbox and deliveries do reads of their own**, on the default queue, because
  their work depends on the answer: checking a signature reads the sender's actor when
  its key is not held (30 seconds at most), a boost reads the post boosted and a post
  about a title not held here reads the document its tag names (25 seconds each), and
  a delivery reads the follower's actor when it has no inbox for it and posts within
  30 seconds. A sender who keeps these slow, from enough addresses to get past
  `FEDI_INBOX_RATELIMIT`, still holds that worker for as long as each lasts. Moving
  those reads off the inbox is another change; this queue does not make it.

Behind a reverse proxy, serve `STATIC_ROOT` at `/static/` and pass `Host`,
`X-Forwarded-Proto` and `X-Forwarded-For` through — federation URLs are built
from what the proxy reports, and the rate limits count what it forwards.
**HTTPS is required, not a hardening step to postpone**: under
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

`TRUSTED_PROXIES` names the machines a forwarded address is believed from — for
the two services above, `127.0.0.1,::1`, the loopback gunicorn is bound behind
written both ways, since a server bound to `localhost` rather than to
`127.0.0.1` is reached over either. Entries are addresses or CIDR networks; a
host name is refused rather than resolved, and so is `0.0.0.0/0`. It is empty by
default, and **while it is empty every visitor shares one rate-limit counter**:
searches, link lookups, rating fetches, claim attempts, inbox deliveries and
sign-ups are all counted against the proxy's own address, so one busy caller
throttles the site for a minute, thirty deliveries a minute is the whole of
federation, and five sign-ups an hour is the whole server's.
Nothing is read from a header unless the request itself arrived from an address
on the list, so a request that reached this application from anywhere else is
counted as itself and its header is never read — which is why the sample
configuration can carry a real value at all. Name the loopback and that line is
drawn around the machine rather than around NGINX: a second vhost, or anything
else on the same host that forwards to gunicorn, lands on the trusted side of
it. **Nothing on that list may be an address a
visitor can connect from**: what is named there is believed, and a range wide
enough to hold a visitor is one in which any of them can pick whose budget to
spend, a named peer's inbox included.

Set it only where the proxy genuinely appends, which in NGINX is

```nginx
proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
```

and nothing else. That variable adds the address NGINX saw to the end of
whatever the caller sent, and the end is what this server reads. Passing the
caller's own header straight through instead — `$http_x_forwarded_for`, or any
rule that copies rather than appends — lets every visitor choose their own
address, and nothing here can tell the difference. `X-Real-IP` and RFC 7239's
`Forwarded` are not read at all, so a proxy that writes only one of those
changes nothing and says nothing about it. Every instance behind the proxy needs
its own line, a staging mirror with its own `.env` included. And bind gunicorn
to a TCP address rather than a unix socket: over a socket there is no address
to carry, and the limits then count nobody at all rather than counting everybody
together.

One consequence is worth knowing before a busy week. The counters live in the
cache, and counting per visitor rather than per proxy turns a handful of entries
into one per visitor per minute — against the `MAX_ENTRIES` ceiling in
`moviebuff/settings.py`, on a file-backed cache that throws a third of itself
away at random on the write that passes it. Nothing breaks when it does; what
suffers is the cached rating fragments sharing that directory, and the counters
themselves, which is to say a budget refills early. Raise the ceiling, or give
the production cache the Redis already running for Celery, if the instance is
busy enough to reach it.

**Every page carries a Content-Security-Policy**, sent by the application with a
nonce drawn for each request; JSON and ActivityPub answers go without. A script or
a style runs only if the server wrote it into the page with that nonce, so an
inline handler, a `javascript:` address or a script slipped into a peer's post or a
profile runs nothing. Images may come from any `https` host — TMDB's posters,
peers' avatars — and from `data:`; scripts, styles, fonts, requests, the service
worker, the manifest and form targets from this origin only, and no page may be
framed. Two consequences for the proxy: it must not add a `Content-Security-Policy`
of its own, since a browser enforces both and the stricter one refuses the nonced
scripts, and nothing it injects into pages — an analytics snippet, say — will run.
`CSP_REPORT_ONLY=True` sends the same policy as
`Content-Security-Policy-Report-Only`: nothing is refused, and what would have been
is reported in the browser's console, for trying a server whose proxy or templates
add something. Nothing collects those reports server-side.

## 5. Checks

```bash
systemctl status moviebuff moviebuff-worker           # both active
systemctl status moviebuff-peer-reads                 # when CELERY_PEER_READS_QUEUE is set
curl -s https://example.com/nodeinfo/2.0 | head -c 200   # JSON naming MovieBuff
curl -so /dev/null -w '%{http_code}\n' https://example.com/manifest.webmanifest
```

A manifest that does not answer `200` means the site will not offer to install.

## 6. Updating a running server

In this order, as the user that owns the code. Skipping a step is the usual
cause of a deployment that "worked" but behaves oddly. Where the code directory
is replaced rather than pulled (§2), the new directory takes the place of
`git pull`: put the new code in place, give it back its `.env` or the link to
it, and run the rest from there.

```bash
cd /home/moviebuff/moviebuff
sudo -u postgres pg_dump moviebuff | gzip > ~/moviebuff-$(date +%Y%m%d-%H%M%S).sql.gz
git pull <remote> main
venv/bin/pip install -r requirements.txt
venv/bin/python manage.py migrate --noinput
venv/bin/python manage.py fetch_frontend_assets
venv/bin/python manage.py collectstatic --noinput
venv/bin/python manage.py compilemessages --ignore=venv
sudo systemctl restart moviebuff moviebuff-worker
sudo systemctl restart moviebuff-beat   # when beat runs as its own unit
sudo systemctl restart moviebuff-peer-reads   # when CELERY_PEER_READS_QUEUE is set
```

Beat reads its schedule once, when it starts: a release that adds an entry to
`CELERY_BEAT_SCHEDULE` runs it only once beat has been restarted.

Once, after the release that brings `fedi.0057`: learn the keys of the followers
already there, so their servers can read posts for followers by a signed GET
(`--limit` bounds one run, which then says how many are left):

```bash
venv/bin/python manage.py remember_follower_keys
```

- **Restart every worker.** Each holds its own copy of the code; leaving one on
  the previous release is how a new activity type ends up unhandled.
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
build artefact read from `JELLYFIN_PLUGIN_DIR` (by default
`jellyfin-plugin/dist/` in the code directory, where the packaging script
writes). It is not in the repository — a compiled assembly does not belong in
git — so **a `git pull` never brings it and the address answers `404` until the
archives are put there**. Until then the Connections panel says the server has
no plugin to offer instead of showing the address.

A deployment that replaces the code directory on every upgrade loses whatever
was inside it: point `JELLYFIN_PLUGIN_DIR` at a directory outside it, and copy
the archives there.

Build once, publish everywhere. The manifest's download addresses are rewritten
to whichever host answered, so the same archive serves a staging server and
production without being rebuilt:

```bash
python3 jellyfin-plugin/package.py --base https://<host>/jellyfin --notes "…"
tar cz -C jellyfin-plugin/dist . | ssh <server> \
    'tar xz -C /home/moviebuff/moviebuff/jellyfin-plugin/dist'  # or JELLYFIN_PLUGIN_DIR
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

The beat schedule holds ten entries, the farewell sweep, the expiry of
sign-ups, the release calendar's nightly pass, the moderation log's
retention, the ageing of closed reports, the deletion of old wrong two-step codes, ended sessions and
expired cache entries, the publication of lists and the reading of other
servers' lists, all in §4, and nothing else here runs on a timer of its own.
Without beat, sign-ups past their time are never deleted: each stops holding its
name and leaves every page, but its applicant's address stays in the table until
the task runs, by beat or by hand
(`python manage.py shell -c "from users.services import expire_sign_ups; expire_sign_ups()"`). The
farewell sweep can also be run by hand — after a worker was down, say, or to see
what is waiting:

```bash
venv/bin/python manage.py sweep_farewells --dry-run
```

It prints what is stranded and what it would do with each: re-queue the ones
still inside the hour their signature is good for, drop the ones past it. Without
`--dry-run` it does both, and it is safe to run at any time — a farewell a worker
is still retrying is left alone, and one already said is gone from the table.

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
Beat's nightly pass does the rest; a server that had an operator's own timer
for it drops that timer once beat runs it, or the pass runs twice. The command
is still there to catch up by hand, or to see what is due:

```bash
venv/bin/python manage.py warm_calendar --dry-run --limit 1000
venv/bin/python manage.py warm_calendar --limit 200
```

Other servers' posts come in for a reason — somebody follows the author, a
followed account answered them, a profile was opened — and stay when the reason
goes. Nothing takes them down on its own. This does, the way Mastodon's
`tootctl statuses remove` does:

```bash
venv/bin/python manage.py prune_remote_posts --dry-run
venv/bin/python manage.py prune_remote_posts
```

A post goes when nobody here follows its author (or has asked to), no member
liked, shared or answered it, no account somebody follows passed it on, no kept
post answers it however far up, and it came in more than `--days` ago (90 by
default). Its reviews on a title's page, the list it carried with that list's
titles, and the lines of its thread go with it. The dry run prints how many
posts would go, by author, and deletes nothing.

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

**A member locked out by two-step sign-in.** Somebody who lost their phone and
their backup codes cannot sign in, and nothing on the site can turn the second
step off for them. Be sure who is asking first — the address they signed up with
was never verified, so it proves nothing on its own — then:

```bash
venv/bin/python manage.py disable_two_factor <username>
```

Their password alone signs them in again, and the moderation log records that it
was done from the command line.

**The archives members ask for.** "Export my data" (Settings › Account) builds a
zip on a worker and keeps it under `EXPORT_DIR`, by default `var/exports/` in the
code directory. Point it at a directory **outside** anything the proxy serves and
outside a code directory replaced on upgrade, writable by the worker that builds
the archive and by the web process that hands it over (it is the same account on
most installs). A file is named `<user id>-<random token>.zip` and is only ever
sent to its owner, by a view; the daily `users.tasks.forget_old_exports` deletes
it, with its row, seven days after it was made, so beat has to run. A member's
archive is also deleted with their account. The directory holds personal data:
back it up nowhere, and give it the permissions of any other private file.
