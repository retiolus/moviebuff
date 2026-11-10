# Translation catalogues.
#
# The flags are not optional decoration — they are what keeps the catalogues
# mergeable when translations arrive from outside this repository:
#
#   --add-location=file  line numbers churn on every edit and turn each
#                        translator's commit into a conflict; the file name is
#                        enough to find a string.
#   --keep-pot           locale/django.pot is committed, and is what an external
#                        platform reads to open a language nobody has started.
#   --no-obsolete        strings deleted from the source leave with them.
#   --ignore             docs/ is prose, and the vendor and env trees are not
#                        ours to translate.
#
# Requires GNU gettext: apt install gettext

PYTHON ?= .venv/bin/python

# Settings read the environment and refuse to import without it, so every target
# has to load a file before it can call manage.py. Override for another one:
#   make compile-messages ENV_FILE=env/.env.prod
#
# DJANGO_ENV=test is what makes the settings module importable here: outside the
# test branch it demands a CELERY_BROKER_URL that env/.env.dev does not carry.
# Extracting strings and building a .mo depend on no environment at all — these
# targets need the settings to import, not a broker to answer.
ENV_FILE ?= env/.env.dev
LOAD_ENV = set -a; . ./$(ENV_FILE); DJANGO_ENV=test; set +a;

MAKEMESSAGES_FLAGS = --add-location=file --keep-pot --no-obsolete \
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

# The PostgreSQL env/.env.dev points at: the major version production runs,
# reachable from this machine only. Its data outlives the container in the
# moviebuff-pgdata volume; `docker rm -f moviebuff-pg && docker volume rm
# moviebuff-pgdata` starts over. The readiness probe goes through TCP because
# the image's first start serves its socket before it has created the database.
DB_CONTAINER = moviebuff-pg

## Start the local PostgreSQL (Docker), creating it on first use
db:
	@docker start $(DB_CONTAINER) >/dev/null 2>&1 || docker run -d --name $(DB_CONTAINER) \
		-e POSTGRES_USER=moviebuff -e POSTGRES_PASSWORD=moviebuff -e POSTGRES_DB=moviebuff \
		-p 127.0.0.1:5439:5432 -v moviebuff-pgdata:/var/lib/postgresql/data \
		postgres:17-alpine >/dev/null
	@until docker exec $(DB_CONTAINER) pg_isready -q -h 127.0.0.1 -U moviebuff; do sleep 1; done

# The tests marked slow are left out unless SLOW is set, as a release wants. The
# database is kept between runs; one left behind by a run stopped halfway through
# a test that walks the migrations no longer migrates, and `make test KEEPDB=`
# builds it afresh.
KEEPDB ?= --keepdb
TEST_FLAGS = --parallel auto $(KEEPDB) $(if $(SLOW),,--exclude-tag slow)

## Run the test suite, or only the labels in TESTS, against it. SLOW=1 adds the slow ones.
test: db
	$(LOAD_ENV) $(PYTHON) manage.py test --noinput $(TEST_FLAGS) $(TESTS)
