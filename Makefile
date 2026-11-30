# Translation catalogues; the flags keep them mergeable with outside translations.
#   --add-location=file  line numbers would conflict on every translator commit
#   --keep-pot           locale/django.pot is committed for external platforms
#   --no-obsolete        deleted strings leave with their source
#   --no-wrap            lines break at newlines only, as Codeberg Translate writes them
# Requires GNU gettext: apt install gettext

PYTHON ?= .venv/bin/python

# Settings refuse to import without an env file: override with ENV_FILE=env/.env.prod.
# DJANGO_ENV=test avoids the CELERY_BROKER_URL that env/.env.dev does not carry.
ENV_FILE ?= env/.env.dev
LOAD_ENV = set -a; . ./$(ENV_FILE); DJANGO_ENV=test; set +a;

MAKEMESSAGES_FLAGS = --add-location=file --keep-pot --no-obsolete --no-wrap \
	--ignore=docs --ignore=.venv --ignore=static/vendor --ignore=env \
	--ignore=jellyfin-plugin

.PHONY: messages compile-messages check-messages db test

## Extract translatable strings into locale/*/LC_MESSAGES/django.po
messages:
	$(LOAD_ENV) $(PYTHON) manage.py makemessages --all $(MAKEMESSAGES_FLAGS)

## Build the .mo files the server reads. Run after every msgid change.
compile-messages:
	$(LOAD_ENV) $(PYTHON) manage.py compilemessages --ignore=.venv

## Fail if the catalogues no longer match the source. For CI.
check-messages:
	$(LOAD_ENV) $(PYTHON) manage.py makemessages --all $(MAKEMESSAGES_FLAGS)
	@git diff --quiet -- locale ':(exclude)*.pot' || { \
		echo "Catalogues are out of date — run 'make messages' and commit locale/."; \
		git --no-pager diff --stat -- locale; \
		exit 1; \
	}

# The PostgreSQL env/.env.dev points at, in the production major version; data lives in the
# moviebuff-pgdata volume (`docker rm -f moviebuff-pg && docker volume rm moviebuff-pgdata` resets).
# The readiness probe uses TCP: the first start serves its socket before creating the database.
DB_CONTAINER = moviebuff-pg

## Start the local PostgreSQL (Docker), creating it on first use
db:
	@docker start $(DB_CONTAINER) >/dev/null 2>&1 || docker run -d --name $(DB_CONTAINER) \
		-e POSTGRES_USER=moviebuff -e POSTGRES_PASSWORD=moviebuff -e POSTGRES_DB=moviebuff \
		-p 127.0.0.1:5439:5432 -v moviebuff-pgdata:/var/lib/postgresql/data \
		postgres:17-alpine >/dev/null
	@until docker exec $(DB_CONTAINER) pg_isready -q -h 127.0.0.1 -U moviebuff; do sleep 1; done

# Slow tests need SLOW=1 (before a release). A kept database left by a run stopped
# mid-migration test fails to migrate: `make test KEEPDB=` rebuilds it.
KEEPDB ?= --keepdb
TEST_FLAGS = --parallel auto $(KEEPDB) $(if $(SLOW),,--exclude-tag slow)

## Run the test suite, or only the labels in TESTS, against it. SLOW=1 adds the slow ones.
test: db
	$(LOAD_ENV) $(PYTHON) manage.py test --noinput $(TEST_FLAGS) $(TESTS)
