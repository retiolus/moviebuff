"""Django settings; values that differ per environment are read from the environment."""

import ipaddress
import os
from pathlib import Path
from urllib.parse import urlparse, urlunparse

import environ
from celery.schedules import crontab
from django.core.exceptions import ImproperlyConfigured

BASE_DIR = Path(__file__).resolve().parent.parent


env = environ.Env()
environ.Env.read_env(os.path.join(BASE_DIR, ".env"))

DJANGO_ENV = env("DJANGO_ENV", default="development")

SECRET_KEY = env("SECRET_KEY")

DEBUG = DJANGO_ENV != "production"

ALLOWED_HOSTS = env.list("ALLOWED_HOSTS")
CSRF_TRUSTED_ORIGINS = env.list("CSRF_TRUSTED_ORIGINS")

# An import's review posts two fields per title it draws, and an export holds thousands.
# The body stays capped by DATA_UPLOAD_MAX_MEMORY_SIZE.
DATA_UPLOAD_MAX_NUMBER_FIELDS = 50_000

# Proxies whose forwarded address is believed; empty reads no forwarded header.
# Never name a range a visitor can connect from: they could pick whose counter to spend.
TRUSTED_PROXIES = [
    entry.strip() for entry in env.list("TRUSTED_PROXIES", default=[]) if entry.strip()
]
for declared_proxy in TRUSTED_PROXIES:
    try:
        declared_network = ipaddress.ip_network(declared_proxy)
    except ValueError as unreadable:
        raise ImproperlyConfigured(
            f"TRUSTED_PROXIES entry {declared_proxy!r} is not an address or a CIDR "
            "network: name one proxy, as 127.0.0.1, ::1 or 10.1.2.0/24"
        ) from unreadable
    if declared_network.prefixlen == 0:
        raise ImproperlyConfigured(
            f"TRUSTED_PROXIES entry {declared_proxy!r} names every address there is: "
            "name the proxy instead"
        )

if DJANGO_ENV == "production":
    CSRF_COOKIE_SECURE = True
    SESSION_COOKIE_SECURE = True
    # HSTS for one hour: a domain wrongly locked to https frees itself within the day.
    # No includeSubDomains or preload: both are near-permanent promises.
    SECURE_HSTS_SECONDS = 3600
    # Redirect here too: nothing checks the proxy in front.
    SECURE_SSL_REDIRECT = True
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    USE_X_FORWARDED_HOST = True
    # Both checks are decisions, not omissions: drop them from here the day either changes.
    SILENCED_SYSTEM_CHECKS = ["security.W005", "security.W021"]
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.filebased.FileBasedCache",
            # Outside the code directory (replaced on upgrade); the rate-limit counters live here
            # too. Empty counts as unset.
            "LOCATION": env("CACHE_DIR", default="") or str(BASE_DIR / "cache"),
            # The default of 300 entries evicts at random and silently refills rate-limit budgets.
            "OPTIONS": {"MAX_ENTRIES": 20000},
        }
    }
else:
    CSRF_COOKIE_SECURE = False
    SESSION_COOKIE_SECURE = False
    SECURE_PROXY_SSL_HEADER = None
    USE_X_FORWARDED_HOST = False
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        }
    }


INSTALLED_APPS = [
    # Ahead of "users", whose admin takes back the device panels these register.
    "django_otp",
    "django_otp.plugins.otp_totp",
    "django_otp.plugins.otp_static",
    "users",
    "movies",
    "fedi",
    "tv",
    "imports",
    "connections",
    "lists",
    "people",
    # After "fedi": it reads its models to say who did what.
    "notifications",
    # After the apps it moderates: it reads their models, and no app imports it.
    "moderation",
    "moviebuff",
    # After "moviebuff", whose year it keeps: a member's recap of a year.
    "recap",
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    # Ahead of everything that can answer with a page.
    "moviebuff.middleware.ContentSecurityPolicyMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    # Between the session and CommonMiddleware, as the locale docs require.
    "django.middleware.locale.LocaleMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    # After authentication: a member's stored choice outranks the browser's header.
    "users.middleware.UserLanguageMiddleware",
    "users.middleware.MemberSeenMiddleware",
    "users.middleware.UserTimeZoneMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    # After the messages, and after the language middleware that fetches the profile.
    "users.middleware.MemberRestrictionMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "moviebuff.middleware.CorrelationIdMiddleware",
    "moviebuff.middleware.RequestLoggingMiddleware",
]

ROOT_URLCONF = "moviebuff.urls"

STATICFILES_DIRS = [
    BASE_DIR / "moviebuff/static",
    BASE_DIR / "static",
]

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [
            BASE_DIR / "moviebuff/templates",
            BASE_DIR / "users/templates",
        ],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "moviebuff.context_processors.navigation",
                "moviebuff.context_processors.version",
                "moviebuff.context_processors.peers",
                "moderation.context_processors.moderation",
                "connections.context_processors.to_sort",
                "imports.context_processors.open_import_of",
                "recap.context_processors.recap_banner",
                "moviebuff.context_processors.csp_nonce",
            ],
        },
    },
]

WSGI_APPLICATION = "moviebuff.wsgi.application"


# PostgreSQL everywhere, as in production: another engine hides what production refuses.
database_url = env.str("DATABASE_URL", default="")
if not database_url:
    raise ImproperlyConfigured(
        "DATABASE_URL is not set: name a PostgreSQL database, as "
        "postgres://user:password@host:5432/name. For development and the tests, "
        "`make db` starts the one env/.env.dev names."
    )
DATABASES = {"default": env.db_url_config(database_url)}
if DATABASES["default"]["ENGINE"] != "django.db.backends.postgresql":
    raise ImproperlyConfigured(
        f"DATABASE_URL names a {DATABASES['default']['ENGINE']} database: "
        "MovieBuff runs on PostgreSQL only."
    )


AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.CommonPasswordValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.NumericPasswordValidator",
    },
]


# Last resort when nothing else picks a language: the source language.
LANGUAGE_CODE = env("LANGUAGE_CODE", default="en")

# A new language: add it here and run `manage.py makemessages -l <code>` (docs/translations.md).
LANGUAGES = [
    ("en", "English"),
    ("fr", "Français"),
    ("eu", "Euskara"),
    ("ca", "Català"),
]

LOCALE_PATHS = [
    BASE_DIR / "locale",
]

# A year, readable by script: the language is no secret and nothing is authorised from it.
LANGUAGE_COOKIE_NAME = "moviebuff_language"
LANGUAGE_COOKIE_AGE = 60 * 60 * 24 * 365
LANGUAGE_COOKIE_SAMESITE = "Lax"
LANGUAGE_COOKIE_HTTPONLY = False

TIME_ZONE = env("TIME_ZONE", default="Europe/Paris")

# Country whose release dates a member sees before choosing; not derivable from the language.
CALENDAR_COUNTRY = env("CALENDAR_COUNTRY", default="FR")

USE_I18N = True

USE_TZ = True


STATIC_URL = env("STATIC_URL", default="/static/")
STATIC_ROOT = env("STATIC_ROOT", default=str(BASE_DIR / "staticfiles"))
# Hashed names let nginx have browsers keep a static file for good; without the manifest
# `collectstatic` writes, every page fails, so it runs before the restart.
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {
        "BACKEND": "moviebuff.static_storage.HashedStaticStorage"
        if DJANGO_ENV == "production"
        else "django.contrib.staticfiles.storage.StaticFilesStorage"
    },
}

STATIC_VENDOR_DIR = BASE_DIR / "static" / "vendor"

BOOTSTRAP_VERSION = env("BOOTSTRAP_VERSION", default="5.3.3")
BOOTSTRAP_ICONS_VERSION = env("BOOTSTRAP_ICONS_VERSION", default="1.11.3")
HTMX_VERSION = env("HTMX_VERSION", default="2.0.7")

BOOTSTRAP_CSS_URL = env(
    "BOOTSTRAP_CSS_URL",
    default=f"https://cdn.jsdelivr.net/npm/bootstrap@{BOOTSTRAP_VERSION}/dist/css/bootstrap.min.css",
)
BOOTSTRAP_JS_URL = env(
    "BOOTSTRAP_JS_URL",
    default=f"https://cdn.jsdelivr.net/npm/bootstrap@{BOOTSTRAP_VERSION}/dist/js/bootstrap.bundle.min.js",
)
BOOTSTRAP_ICONS_CSS_URL = env(
    "BOOTSTRAP_ICONS_CSS_URL",
    default=f"https://cdn.jsdelivr.net/npm/bootstrap-icons@{BOOTSTRAP_ICONS_VERSION}/font/bootstrap-icons.css",
)
BOOTSTRAP_ICONS_WOFF2_URL = env(
    "BOOTSTRAP_ICONS_WOFF2_URL",
    default=f"https://cdn.jsdelivr.net/npm/bootstrap-icons@{BOOTSTRAP_ICONS_VERSION}/font/fonts/bootstrap-icons.woff2",
)
HTMX_JS_URL = env(
    "HTMX_JS_URL",
    default=f"https://cdn.jsdelivr.net/npm/htmx.org@{HTMX_VERSION}/dist/htmx.min.js",
)

FRONTEND_ASSETS = {
    "bootstrap_css": {
        "url": BOOTSTRAP_CSS_URL,
        "path": "bootstrap/bootstrap.min.css",
        "sha256": "3c8f27e6009ccfd710a905e6dcf12d0ee3c6f2ac7da05b0572d3e0d12e736fc8",
    },
    "bootstrap_js": {
        "url": BOOTSTRAP_JS_URL,
        "path": "bootstrap/bootstrap.bundle.min.js",
        "sha256": "0833b2e9c3a26c258476c46266e6877fc75218625162e0460be9a3a098a61c6c",
    },
    "bootstrap_icons_css": {
        "url": BOOTSTRAP_ICONS_CSS_URL,
        "path": "bootstrap-icons/bootstrap-icons.css",
        "sha256": "4ffa6bea4304d2eda418683f56261685ed47bf00995039f27e5ad62d53938d2d",
    },
    "bootstrap_icons_woff2": {
        "url": BOOTSTRAP_ICONS_WOFF2_URL,
        "path": "bootstrap-icons/fonts/bootstrap-icons.woff2",
        "sha256": "476adf42b40325098fcfa8b36ab3e769186bb4f6ce6a249753e2e1a9c22bf99e",
    },
    "htmx_js": {
        "url": HTMX_JS_URL,
        "path": "htmx/htmx.min.js",
        "sha256": "60231ae6ba9db3825eb15a261122d5f55921c4d53b66bf637dc18b4ee27c79f9",
    },
}

AUTO_FETCH_ASSETS = env.bool("AUTO_FETCH_ASSETS", default=True)
LOG_REQUESTS = env.bool("LOG_REQUESTS", default=False)
# Reports the page policy in the console without enforcing it.
CSP_REPORT_ONLY = env.bool("CSP_REPORT_ONLY", default=False)
# True only on a server that may lose its data.
DEV_SERVER_NOTICE = env.bool("DEV_SERVER_NOTICE", default=False)


DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

LOGIN_URL = "login"
# Where "/" sends a member.
LOGIN_REDIRECT_URL = "/subscribed"

TMDB_API_KEY = env("TMDB_API_KEY")

DOMAIN_NAME = env("DOMAIN_NAME")

GRAVATAR_PROFILE_ENDPOINT = env(
    "GRAVATAR_PROFILE_ENDPOINT", default="https://api.gravatar.com/v3/profiles/"
)
GRAVATAR_AVATAR_ENDPOINT = env("GRAVATAR_AVATAR_ENDPOINT", default="https://gravatar.com/avatar/")
GRAVATAR_AVATAR_PARAMS = env("GRAVATAR_AVATAR_PARAMS", default="s=400&d=mp&r=g")


FEDI_LOG_LEVEL = env("FEDI_LOG_LEVEL", default="INFO")

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "fedi_json": {"()": "fedi.log.FediJsonFormatter"},
    },
    "handlers": {
        "fedi": {
            "class": "logging.StreamHandler",
            "formatter": "fedi_json",
            "level": FEDI_LOG_LEVEL,
        },
    },
    "loggers": {
        "fedi": {"handlers": ["fedi"], "level": FEDI_LOG_LEVEL, "propagate": False},
        "fedi.http": {
            "handlers": ["fedi"],
            "level": FEDI_LOG_LEVEL,
            "propagate": False,
        },
        # Its debug line carries the full address, TMDB's key included.
        "urllib3.connectionpool": {"level": "INFO"},
    },
}

ACTIVITYPUB_ENABLED = env.bool("ACTIVITYPUB_ENABLED", default=True)
ACTIVITYPUB_DOMAIN = env("ACTIVITYPUB_DOMAIN", default="")
parsed_domain = urlparse(ACTIVITYPUB_DOMAIN)
if parsed_domain.scheme != "https" or not parsed_domain.netloc:
    raise ImproperlyConfigured("ACTIVITYPUB_DOMAIN must be an https URL")
ACTIVITYPUB_DOMAIN = urlunparse(("https", parsed_domain.netloc, "", "", "", ""))
# What an authenticator app files a member's codes under.
OTP_TOTP_ISSUER = parsed_domain.hostname
# Contact in the Wikidata User-Agent (Wikimedia requires one): e-mail or page; defaults to the
# server.
WIKIDATA_CONTACT = env("WIKIDATA_CONTACT", default="")
# Where this server's own code can be read, as the AGPL asks of a modified server.
SOURCE_URL = env("SOURCE_URL", default="")
# False sends no request to Codeberg, which would otherwise see this server's address.
RELEASE_CHECK_ENABLED = env.bool("RELEASE_CHECK_ENABLED", default=True)
# Instance facts for NodeInfo; the software identity is in fedi/views.py.
NODEINFO_NODE_NAME = env("NODEINFO_NODE_NAME", default="MovieBuff")
NODEINFO_NODE_DESCRIPTION = env(
    "NODEINFO_NODE_DESCRIPTION",
    default="A federated social network for movie and TV lovers.",
)
# "open", "approval" or "closed"; NodeInfo says open unless closed, as Mastodon does.
REGISTRATION_MODES = ("open", "approval", "closed")
REGISTRATION_MODE = env.str("REGISTRATION_MODE", default="approval")
if REGISTRATION_MODE not in REGISTRATION_MODES:
    raise ImproperlyConfigured(f"REGISTRATION_MODE must be one of {', '.join(REGISTRATION_MODES)}")
# Mastodon's own cap: a long post with its context and signatures fits under it.
FEDI_INBOX_MAX_BODY = env.int("FEDI_INBOX_MAX_BODY", default=1024 * 1024)
# POSTs per minute from one address: what a relay or a bridge sends in one wave.
FEDI_INBOX_RATELIMIT = env.int("FEDI_INBOX_RATELIMIT", default=600)
# Of those, signed by a key not held yet: each sends a worker to the sender's chosen host.
FEDI_INBOX_NEW_KEY_RATELIMIT = env.int("FEDI_INBOX_NEW_KEY_RATELIMIT", default=30)
# Signed GETs per minute from one address: what a peer reading its followers' posts spends.
FEDI_SIGNED_GET_RATELIMIT = env.int("FEDI_SIGNED_GET_RATELIMIT", default=300)
FEDI_ACTOR_CACHE_TTL = env.int("FEDI_ACTOR_CACHE_TTL", default=3600)
# Every fetch is signed by the server's actor unless a member's key is called for.
FEDI_SIGNED_FETCH_ENABLED = env.bool("FEDI_SIGNED_FETCH_ENABLED", default=True)
FEDI_PUSH_UPDATES_ENABLED = env.bool("FEDI_PUSH_UPDATES_ENABLED", default=False)

# Web Push (RFC 8030, VAPID RFC 8292), off without a key pair: `manage.py webpush_keys` mints one.
# The contact is what a push service complains to, and some refuse without one.

WEBPUSH_PUBLIC_KEY = env("WEBPUSH_PUBLIC_KEY", default="")
WEBPUSH_PRIVATE_KEY = env("WEBPUSH_PRIVATE_KEY", default="")
WEBPUSH_CONTACT = env("WEBPUSH_CONTACT", default="")
WEBPUSH_ENABLED = bool(WEBPUSH_PUBLIC_KEY and WEBPUSH_PRIVATE_KEY)
# How long a push service holds a message for an offline device.
WEBPUSH_TTL = env.int("WEBPUSH_TTL", default=86400)

# E-mail is optional: without a host nothing is sent and the content is still shown in the app.
EMAIL_HOST = env("EMAIL_HOST", default="")
EMAIL_PORT = env.int("EMAIL_PORT", default=587)
EMAIL_HOST_USER = env("EMAIL_HOST_USER", default="")
EMAIL_HOST_PASSWORD = env("EMAIL_HOST_PASSWORD", default="")
EMAIL_USE_TLS = env.bool("EMAIL_USE_TLS", default=True)
EMAIL_USE_SSL = env.bool("EMAIL_USE_SSL", default=False)
if EMAIL_USE_TLS and EMAIL_USE_SSL:
    raise ImproperlyConfigured("EMAIL_USE_TLS and EMAIL_USE_SSL cannot both be on")
EMAIL_BACKEND = "moviebuff.mail.EmailBackend"
# Name checked against the certificate when the mail server is reached at 127.0.0.1.
EMAIL_TLS_SERVER_NAME = env("EMAIL_TLS_SERVER_NAME", default="")
if EMAIL_TLS_SERVER_NAME:
    try:
        email_host_is_this_machine = ipaddress.ip_address(EMAIL_HOST).is_loopback
    except ValueError:
        email_host_is_this_machine = EMAIL_HOST == "localhost"
    if not email_host_is_this_machine:
        raise ImproperlyConfigured(
            "EMAIL_TLS_SERVER_NAME is only for a mail server on this machine: "
            "set EMAIL_HOST to 127.0.0.1, ::1 or localhost, or leave the name empty"
        )
    if not (EMAIL_USE_TLS or EMAIL_USE_SSL):
        raise ImproperlyConfigured(
            "EMAIL_TLS_SERVER_NAME names a certificate, and without EMAIL_USE_TLS "
            "or EMAIL_USE_SSL none is asked for"
        )
# Bounds how long one send waits: a mail server that does not answer holds a worker, never a page.
EMAIL_TIMEOUT = env.int("EMAIL_TIMEOUT", default=10)
DEFAULT_FROM_EMAIL = env("DEFAULT_FROM_EMAIL", default="") or f"noreply@{parsed_domain.hostname}"
SERVER_EMAIL = DEFAULT_FROM_EMAIL

# Served from outside the code directory, which is replaced on upgrade.
JELLYFIN_PLUGIN_DIR = Path(
    env("JELLYFIN_PLUGIN_DIR", default="") or BASE_DIR / "jellyfin-plugin" / "dist"
)

# Never a directory the web server serves: a view hands an archive to its owner.
EXPORT_DIR = Path(env("EXPORT_DIR", default="") or BASE_DIR / "var" / "exports")

# The test runner fails any test that reaches the network (moviebuff/test_runner.py).
TEST_RUNNER = "moviebuff.test_runner.NoNetworkRunner"

if DJANGO_ENV == "test":
    CELERY_BROKER_URL = env("CELERY_BROKER_URL", default="memory://")
    CELERY_RESULT_BACKEND = env("CELERY_RESULT_BACKEND", default="cache+memory://")
    # The default hasher is slow, and every test member pays for it.
    PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
else:
    CELERY_BROKER_URL = env("CELERY_BROKER_URL")
    CELERY_RESULT_BACKEND = env("CELERY_RESULT_BACKEND", default=None)

CELERY_TASK_ALWAYS_EAGER = env.bool("CELERY_TASK_ALWAYS_EAGER", default=DJANGO_ENV == "test")

# Queue for reads from a peer on this server's initiative; unset keeps the default queue,
# since a queue with no worker piles up.
CELERY_PEER_READS_QUEUE = env("CELERY_PEER_READS_QUEUE", default="")
CELERY_TASK_ROUTES = ("moviebuff.celery.route_peer_reads",)

# Needs `celery beat` beside the worker ("Processes" in docs/deployment.md).
# The farewell sweep recovers a `Delete` stranded by a broker that dropped its retry chain.
CELERY_BEAT_SCHEDULE = {
    "sweep-farewells": {
        "task": "fedi.tasks.sweep_farewells",
        # Well under the hour a farewell's signature stays good.
        "schedule": 600,
    },
    "expire-sign-ups": {
        "task": "users.tasks.expire_unanswered_sign_ups",
        "schedule": crontab(minute=37),
    },
    "end-due-restrictions": {
        "task": "moderation.tasks.end_due_restrictions",
        "schedule": crontab(minute=23),
    },
    "erase-suspended-accounts": {
        "task": "moderation.tasks.erase_suspended_accounts",
        "schedule": crontab(minute=41),
    },
    # Daily: the sign-up address is kept a year.
    "forget-old-origins": {
        "task": "users.tasks.forget_old_origins",
        "schedule": crontab(hour=5, minute=31),
    },
    # Daily: an archive can be fetched for seven days.
    "forget-old-exports": {
        "task": "users.tasks.forget_old_exports",
        "schedule": crontab(hour=5, minute=47),
    },
    # Nightly: titles never asked about, a month past their last answer, or edited too recently.
    "look-up-wikidata-ids": {
        "task": "moviebuff.tasks.sweep_wikidata_ids",
        "schedule": crontab(hour=3, minute=19),
        "kwargs": {"limit": 1000},
    },
    # A crontab, not an interval: a beat that lost its schedule file still runs it nightly.
    "warm-calendar": {
        "task": "moviebuff.tasks.warm_calendar",
        "schedule": crontab(hour=4, minute=37),
        "kwargs": {"limit": 200},
    },
    "anonymise-moderation-log": {
        "task": "moderation.tasks.anonymise_old_moderation_log",
        "schedule": crontab(hour=4, minute=53),
    },
    "age-old-reports": {
        "task": "moderation.tasks.age_old_reports",
        "schedule": crontab(hour=5, minute=13),
    },
    # Hourly: no wrong code outlives the privacy policy's retention by more than an hour.
    "forget-wrong-codes": {
        "task": "users.tasks.forget_wrong_codes",
        "schedule": crontab(minute=57),
    },
    "clear-expired-sessions": {
        "task": "moviebuff.tasks.clear_expired_sessions",
        "schedule": crontab(hour=5, minute=7),
    },
    # Hourly: the per-address counters are cache entries the privacy policy bounds too.
    "forget-expired-cache-entries": {
        "task": "moviebuff.tasks.forget_expired_cache_entries",
        "schedule": crontab(minute=17),
    },
    # Published 50 to 80 s after the last change (lists.services.QUIET).
    "publish-quiet-lists": {
        "task": "lists.tasks.publish_quiet_lists",
        "schedule": 30,
    },
    # Read a minute after the peer's last change (fedi.services.remote_lists.READ_DELAY).
    "read-peer-lists": {
        "task": "fedi.tasks.read_peer_lists",
        "schedule": 60,
    },
    # Daily: kept as long as the moderators set.
    "forget-held-mentions": {
        "task": "fedi.tasks.forget_held_mentions",
        "schedule": crontab(hour=5, minute=3),
    },
    "watch-health": {
        "task": "moderation.tasks.watch_health",
        "schedule": 600,
    },
    "settle-vanished-alerts": {
        "task": "moderation.tasks.settle_vanished_alerts",
        "schedule": crontab(minute=19),
    },
    # Hourly; Codeberg is asked at most once a day, or when a worker starts on a new version.
    "check-for-release": {
        "task": "moderation.tasks.check_for_release",
        "schedule": crontab(minute=11),
    },
    # Hourly: an alert the staff dealt with goes a week later.
    "forget-handled-alerts": {
        "task": "notifications.tasks.forget_handled_alerts",
        "schedule": crontab(minute=29),
    },
}
