"""Which code this server runs, as Git describes it from the last release tag.

A release is a ``vX.Y.Z`` tag and nothing else: no number is written by hand. A
server on that tag says ``0.2.0``; one that runs past it says how far and on
which commit, ``0.2.0+5.4802b251`` — build metadata, which SemVer orders after
the release it names — and ``.modified`` when it serves changes nobody
committed, as the development server does.
"""

import logging
import re
import subprocess
from dataclasses import dataclass
from functools import cache
from pathlib import Path

logger = logging.getLogger(__name__)

REPOSITORY = "https://codeberg.org/retiolus/moviebuff"

ROOT = Path(__file__).resolve().parent.parent
# Filled in by `git archive` (export-subst, see .gitattributes): an install
# unpacked from a release archive has no history to ask.
ARCHIVED = Path(__file__).with_name("VERSION")

# "v0.2.0", "v0.2.0-5-g4802b251", or a bare commit before any release was tagged.
DESCRIBED = re.compile(
    r"^(?:v(?P<release>\d+\.\d+\.\d+)(?:-(?P<commits>\d+)-g(?P<commit>[0-9a-f]+))?"
    r"|(?P<untagged>[0-9a-f]{4,}))"
    r"(?P<modified>-dirty)?$"
)
# What SemVer calls the code before its first release.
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
        """Where the code it names can be read, when it can be read anywhere."""
        if self.is_release:
            return f"{REPOSITORY}/releases/tag/v{self.release}"
        if self.commit and not self.modified:
            return f"{REPOSITORY}/commit/{self.commit}"
        return None


def parse(described: str | None) -> Version:
    """Read what ``git describe --long --always --dirty`` or an archive said about the code."""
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
    """Return the version of the code this process was started from."""
    return parse(_described())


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
