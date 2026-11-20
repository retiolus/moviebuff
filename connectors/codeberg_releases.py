"""The official MovieBuff repository on Codeberg, read for its releases.

Three questions, all public, none signed in: which ``vX.Y.Z`` tags the
repository carries, whether a given commit is in the history of its ``main``,
and what its changelog said at a tag. The changelog is read rather than a release's notes because a
release on Codeberg exists only once somebody writes one, while the changelog
is in every tag, and holds the sections of every version before it.

Whatever comes back is somebody else's answer: each call is bounded in time and
size, follows no redirect, and comes back ``None`` when it cannot be read, which
the caller takes as "could not tell" rather than as "no".
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from urllib.parse import quote, urlsplit

from ._http import fetch

CONNECT_TIMEOUT = 5
READ_TIMEOUT = 10
# Fifty tags are a few kilobytes; a changelog a few dozen. Past these, it is
# not what was asked for.
TAGS_MAX_BYTES = 256 * 1024
# A commit of main compares in under a hundred bytes; one ahead of it lists the
# commits and files it adds, and past this many it is unknown, not a yes.
COMPARE_MAX_BYTES = 2 * 1024 * 1024
CHANGELOG_MAX_BYTES = 1024 * 1024
TAGS_PER_PAGE = 50
# Where releases are cut, and so what official code descends from.
MAIN = "main"
# What Codeberg serves a Markdown file as: plain text, or Markdown where a server maps it.
TEXT_TYPES = {"text/plain", "text/markdown"}

NUMBER = r"(?:0|[1-9]\d{0,5})"
RELEASE_TAG = re.compile(rf"^v(?P<version>{NUMBER}\.{NUMBER}\.{NUMBER})$")
COMMIT = re.compile(r"^[0-9a-f]{4,64}$")
# "## 0.2.0 — 2026-11-20", or "## [0.2.0]" as Keep a Changelog has it: a version's
# section, whatever follows its number.
SECTION = re.compile(r"^##[ \t]+\[?v?(\d+\.\d+\.\d+)\b", re.MULTILINE)
HEADING = re.compile(r"^###[ \t]+(.+?)[ \t]*#*[ \t]*$", re.MULTILINE)


def as_tuple(version: str) -> tuple[int, int, int]:
    """Return ``"0.2.1"`` as ``(0, 2, 1)``, the order SemVer gives releases."""
    major, minor, patch = version.split(".")
    return int(major), int(minor), int(patch)


@dataclass(frozen=True)
class Repository:
    """Where a repository lives on a Forgejo server such as Codeberg."""

    host: str
    owner: str
    name: str
    user_agent: str = "MovieBuff"

    @classmethod
    def at(cls, address: str, *, user_agent: str = "MovieBuff") -> Repository:
        """Read ``https://codeberg.org/owner/name``; only an ``https`` address is accepted."""
        parts = urlsplit(address)
        path = [piece for piece in parts.path.split("/") if piece]
        if parts.scheme != "https" or not parts.hostname or len(path) != 2:
            raise ValueError(address)
        return cls(parts.hostname, path[0], path[1], user_agent)

    @property
    def api(self) -> str:
        return f"https://{self.host}/api/v1/repos/{quote(self.owner)}/{quote(self.name)}"

    @property
    def headers(self) -> dict[str, str]:
        return {"Accept": "application/json", "User-Agent": self.user_agent}

    @property
    def timeout(self) -> tuple[float, float]:
        return (CONNECT_TIMEOUT, READ_TIMEOUT)


def release_tags(repository: Repository) -> dict[str, str] | None:
    """Return the repository's release tags, as ``{"0.2.1": commit}``, or ``None``.

    The newest tags come first and fifty are read: a release older than the
    fifty newest is not one a server has yet to hear of. A tag named otherwise
    than ``vX.Y.Z`` is not a release and is left out.
    """
    answer = _json(
        fetch(
            "GET",
            f"{repository.api}/tags?limit={TAGS_PER_PAGE}",
            headers=repository.headers,
            timeout=repository.timeout,
            max_bytes=TAGS_MAX_BYTES,
        )
    )
    if not isinstance(answer, list):
        return None
    tags = {}
    for tag in answer:
        if not isinstance(tag, dict) or not isinstance(tag.get("name"), str):
            continue
        found = RELEASE_TAG.match(tag["name"])
        commit = tag.get("commit")
        sha = commit.get("sha") if isinstance(commit, dict) else None
        if found and isinstance(sha, str) and COMMIT.match(sha):
            tags[found["version"]] = sha
    return tags


def on_main(repository: Repository, commit: str) -> bool | None:
    """Say whether ``commit``, abbreviated or not, is in the history of ``main``, or ``None``.

    Asked as a comparison from ``main`` to the commit, which counts the commits
    the latter has that ``main`` lacks: none for one of its own, some for a
    branch or a fork's pull request, which the repository holds too, and "not
    found" for a commit it never saw. Anything else says nothing either way.
    """
    if not COMMIT.match(commit):
        return False
    answer = fetch(
        "GET",
        f"{repository.api}/compare/{MAIN}...{commit}",
        headers=repository.headers,
        timeout=repository.timeout,
        max_bytes=COMPARE_MAX_BYTES,
    )
    if answer is None:
        return None
    if answer.status == 404:
        return False
    found = _json(answer)
    ahead = found.get("total_commits") if isinstance(found, dict) else None
    if not isinstance(ahead, int) or isinstance(ahead, bool) or ahead < 0:
        return None
    return ahead == 0


def changelog_at(repository: Repository, version: str) -> str | None:
    """Return ``CHANGELOG.md`` as it stood at release ``version``, or ``None``.

    Read through the API, which answers with the file or with an error and
    never with a page meant for a browser; a release without the file is an
    empty changelog, which says nothing of what it fixes.
    """
    as_tuple(version)
    answer = fetch(
        "GET",
        f"{repository.api}/raw/CHANGELOG.md?ref=v{version}",
        headers={"User-Agent": repository.user_agent},
        timeout=repository.timeout,
        max_bytes=CHANGELOG_MAX_BYTES,
    )
    if answer is not None and answer.status == 404:
        return ""
    if answer is None or answer.status != 200:
        return None
    kind = answer.headers.get("Content-Type", "").split(";")[0].strip().lower()
    if kind not in TEXT_TYPES:
        return None
    try:
        return answer.body.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _json(answer):
    """Decode a 200's JSON body, or ``None``: anything else is no answer.

    A deep enough nest of brackets fits under any size cap and takes the
    decoder past Python's recursion limit, which is no ``ValueError``.
    """
    if answer is None or answer.status != 200:
        return None
    try:
        return json.loads(answer.body)
    except (ValueError, RecursionError):
        return None


def sections(changelog: str) -> dict[str, set[str]]:
    """Return each version's section of a changelog by the headings it holds.

    ``{"0.2.1": {"security", "fixed"}}``, headings lower-cased: what Keep a
    Changelog calls Added, Changed, Fixed, Security, plus this project's
    Upgrading. A version without headings holds none, and ``## Unreleased`` is
    no version.
    """
    found: dict[str, set[str]] = {}
    starts = list(SECTION.finditer(changelog))
    for index, start in enumerate(starts):
        end = starts[index + 1].start() if index + 1 < len(starts) else len(changelog)
        # A later heading of the same version adds to it rather than replacing it.
        headings = found.setdefault(start[1], set())
        for heading in HEADING.finditer(changelog, start.end(), end):
            headings.add(heading[1].strip().lower())
    return found
