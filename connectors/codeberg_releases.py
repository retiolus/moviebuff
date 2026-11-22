"""The official MovieBuff repository on Codeberg: release tags, ``main`` ancestry, changelogs.

Every call is bounded, follows no redirect and gives ``None`` for "could not tell", not "no".
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from urllib.parse import quote, urlsplit

from ._http import fetch

CONNECT_TIMEOUT = 5
READ_TIMEOUT = 10
# Past these sizes the answer is not what was asked for.
TAGS_MAX_BYTES = 256 * 1024
# One ahead of main lists its added commits and files: past this many it is unknown, not a yes.
COMPARE_MAX_BYTES = 2 * 1024 * 1024
CHANGELOG_MAX_BYTES = 1024 * 1024
TAGS_PER_PAGE = 50
# Where releases are cut, so what official code descends from.
MAIN = "main"
# Codeberg serves Markdown as plain text, or as Markdown where a server maps it.
TEXT_TYPES = {"text/plain", "text/markdown"}

NUMBER = r"(?:0|[1-9]\d{0,5})"
RELEASE_TAG = re.compile(rf"^v(?P<version>{NUMBER}\.{NUMBER}\.{NUMBER})$")
COMMIT = re.compile(r"^[0-9a-f]{4,64}$")
# "## 0.2.0 — 2026-11-20" or "## [0.2.0]" (Keep a Changelog): a version's section.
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
    """Return release tags as ``{"0.2.1": commit}``, or ``None``; only the fifty newest ``vX.Y.Z``
    tags are read.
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
    """Say whether ``commit`` is in the history of ``main``, or ``None``.

    Asked as a compare from ``main``: none ahead is yes, "not found" is no, else unknown.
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
    """Return ``CHANGELOG.md`` as it stood at release ``version``, or ``None``; a tag without the
    file has an empty one.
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
    """Decode a 200's JSON body, or ``None``; deep nesting raises ``RecursionError``, not
    ``ValueError``.
    """
    if answer is None or answer.status != 200:
        return None
    try:
        return json.loads(answer.body)
    except (ValueError, RecursionError):
        return None


def sections(changelog: str) -> dict[str, set[str]]:
    """Return each version's lower-cased changelog headings, e.g. ``{"0.2.1": {"security",
    "fixed"}}``; ``## Unreleased`` is no version.
    """
    found: dict[str, set[str]] = {}
    starts = list(SECTION.finditer(changelog))
    for index, start in enumerate(starts):
        end = starts[index + 1].start() if index + 1 < len(starts) else len(changelog)
        # A later heading of the same version adds to it.
        headings = found.setdefault(start[1], set())
        for heading in HEADING.finditer(changelog, start.end(), end):
            headings.add(heading[1].strip().lower())
    return found
