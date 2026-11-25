"""Which code this server runs, as Git describes it from the last release tag.

Never written by hand: ``0.2.0`` on a tag, ``0.2.0+5.4802b251`` past it, ``.modified`` when dirty.
"""

import logging
import re
import subprocess
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from django.conf import settings

logger = logging.getLogger(__name__)

REPOSITORY = "https://codeberg.org/retiolus/moviebuff"

ROOT = Path(__file__).resolve().parent.parent
# Filled in by `git archive` (export-subst, see .gitattributes): an unpacked release archive has no
# history.
ARCHIVED = Path(__file__).with_name("VERSION")

# "v0.2.0", "v0.2.0-5-g4802b251", or a bare commit before any release was tagged.
DESCRIBED = re.compile(
    r"^(?:v(?P<release>\d+\.\d+\.\d+)(?:-(?P<commits>\d+)-g(?P<commit>[0-9a-f]+))?"
    r"|(?P<untagged>[0-9a-f]{4,}))"
    r"(?P<modified>-dirty)?$"
)
UNRELEASED = "0.0.0"
UNKNOWN = "unknown"


@dataclass(frozen=True)
class Version:
    release: str = ""
    commits: int = 0
    commit: str = ""
    modified: bool = False

    def __str__(self) -> str:
        if self.is_release:
            return self.release
        build = [str(self.commits)] if self.release else []
        build += [self.commit] if self.commit else []
        build += ["modified"] if self.modified else []
        if not build:
            return UNKNOWN
        return f"{self.release or UNRELEASED}+{'.'.join(build)}"

    @property
    def is_release(self) -> bool:
        return bool(self.release) and not self.commits and not self.modified

    @property
    def url(self) -> str | None:
        if self.is_release:
            return f"{source_url()}/releases/tag/v{self.release}"
        if self.commit and not self.modified:
            return f"{source_url()}/commit/{self.commit}"
        return None


def parse(described: str | None) -> Version:
    found = DESCRIBED.match((described or "").strip())
    if not found:
        return Version()
    return Version(
        release=found["release"] or "",
        commits=int(found["commits"] or 0),
        commit=found["commit"] or found["untagged"] or "",
        modified=bool(found["modified"]),
    )


@cache
def running_version() -> Version:
    return parse(_described())


def source_url() -> str:
    """Where the code this server runs can be read: its own when it names one, else the official."""
    return settings.SOURCE_URL or REPOSITORY


def user_agent(contact: str = "") -> str:
    """Name this server in a request, the way Mastodon names itself."""
    return f"MovieBuff/{running_version()} ({contact or f'+{settings.ACTIVITYPUB_DOMAIN}/'})"


def _described() -> str | None:
    if not (ROOT / ".git").exists():
        text = ARCHIVED.read_text(encoding="utf-8").strip()
        return None if text.startswith("$Format") else text
    try:
        done = subprocess.run(
            [
                "git",
                # The checkout may belong to another account than the one serving it.
                "-c",
                f"safe.directory={ROOT}",
                "describe",
                "--tags",
                "--long",
                "--always",
                "--dirty",
                "--abbrev=8",
                "--match",
                "v[0-9]*",
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        )
    except (OSError, subprocess.SubprocessError) as error:
        logger.warning("version.undescribed %s", error)
        return None
    return done.stdout
