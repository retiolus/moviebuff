#!/usr/bin/env python3
"""Build the plugin and write the repository a Jellyfin can install it from.

A Jellyfin administrator does not install a file. They add a repository address,
and their server reads a manifest from it, finds a version whose ABI matches
theirs, downloads the zip and checks it against a sum. So a release is three
things that have to agree — the assembly, the archive, and the line in the
manifest naming its checksum — and getting them to agree by hand is exactly the
sort of job that silently ships a plugin nobody can install.

The manifest is regenerated whole rather than appended to, and every version
already in it is carried across. Two reasons, and the second is the real one: a
server picks the highest version whose ``targetAbi`` it can load, so a manifest
holding several is how one address serves people who have not upgraded yet.

That is also the whole answer to a Jellyfin major release. A plugin is loaded
into the server's own process and compiled against its assemblies, so one binary
cannot serve two generations of them: 12.0 moved ``IHasWebPages`` out of the
assembly a 10.11 build names, and a build that names it will not load there. What
does serve both is one manifest holding a build per ABI, each declaring its own,
so a server that has not upgraded keeps finding the last release it can run
instead of being offered one it cannot.

``--base`` is where the archive will be reachable from, which is not something
this script can know: it is a Codeberg release today and could be this project's
own domain tomorrow, and the manifest has to name the one that will actually
answer when somebody's server goes looking. ``--abi`` is asked for on the same
line and never inferred: the assembly being packaged targets one server
generation, and saying which one is the packager's job.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import shutil
import subprocess
import sys
import zipfile

HERE = pathlib.Path(__file__).resolve().parent
DIST = HERE / "dist"

GUID = "49fa2047-d3d7-4882-a397-8d415329a9ed"
NAME = "MovieBuff"
BLURB = "Tells a MovieBuff account what you watch here, as you watch it."
OVERVIEW = "Report what you watch to MovieBuff."
# What the server compares its own version against. Not the framework the
# assembly targets, and not the version of Jellyfin anybody happens to run: the
# four-part ABI a plugin declares itself compatible with. A default rather than a
# constant, because one build serves one of them and the manifest holds several.
DEFAULT_ABI = "12.0.0.0"


def project() -> str:
    """Return the project file, which is the one place this build is described."""
    return (HERE / "MovieBuff.Jellyfin.csproj").read_text(encoding="utf-8")


def element(said: str, tag: str) -> str:
    """Return what one element of the project file holds."""
    start = said.index(f"<{tag}>") + len(tag) + 2
    return said[start : said.index(f"</{tag}>", start)]


def version() -> str:
    """Read the version out of the project file, which is the one place it is set."""
    return element(project(), "Version")


def built() -> pathlib.Path:
    """Return where the compiler wrote the assembly, by asking rather than assuming.

    A framework frozen here is a trap that springs once per major Jellyfin
    release: the server moves to a newer .NET, the project file follows it because
    it has to, and a path left behind sends this script looking for an assembly
    that was never written there. The failure reads as a broken build rather than
    as the stale constant it is, so the project file is asked every time.
    """
    return HERE / "bin" / "Release" / element(project(), "TargetFramework")


def build() -> None:
    subprocess.run(
        ["dotnet", "build", "-c", "Release", "--nologo"],
        cwd=HERE,
        check=True,
        env={"DOTNET_CLI_TELEMETRY_OPTOUT": "1", "PATH": "/usr/bin:/bin:/usr/local/bin"},
    )


def archive(number: str, abi: str) -> pathlib.Path:
    """Write the zip a server downloads: the assembly, and what it is, at the root.

    Flat on purpose. Jellyfin extracts the archive straight into a directory it
    names itself, so a zip carrying a folder of its own would land the assembly
    one level too deep and the plugin would simply never appear.
    """
    DIST.mkdir(exist_ok=True)
    made = DIST / f"{NAME}_{number}.zip"
    meta = {
        "category": "General",
        "changelog": "",
        "description": BLURB,
        "guid": GUID,
        "name": NAME,
        "overview": OVERVIEW,
        "owner": NAME,
        "targetAbi": abi,
        "timestamp": stamp(),
        "version": number,
    }
    with zipfile.ZipFile(made, "w", zipfile.ZIP_DEFLATED) as into:
        into.write(built() / f"{NAME}.Jellyfin.dll", f"{NAME}.Jellyfin.dll")
        into.writestr("meta.json", json.dumps(meta, indent=2))
    return made


def stamp() -> str:
    """Return the moment of this release, stated by the clock rather than guessed."""
    return subprocess.run(
        ["date", "-u", "+%Y-%m-%dT%H:%M:%SZ"], capture_output=True, text=True, check=True
    ).stdout.strip()


def manifest(number: str, made: pathlib.Path, base: str, notes: str, abi: str) -> pathlib.Path:
    """Rewrite the manifest, keeping every version already published in it."""
    where = DIST / "manifest.json"
    kept = []
    if where.exists():
        held = json.loads(where.read_text(encoding="utf-8"))
        if held and isinstance(held, list):
            kept = [one for one in held[0].get("versions", []) if one.get("version") != number]
    entry = {
        "version": number,
        "changelog": notes,
        "targetAbi": abi,
        "sourceUrl": f"{base.rstrip('/')}/{made.name}",
        "checksum": hashlib.md5(made.read_bytes(), usedforsecurity=False).hexdigest(),
        "timestamp": stamp(),
    }
    where.write_text(
        json.dumps(
            [
                {
                    "guid": GUID,
                    "name": NAME,
                    "description": BLURB,
                    "overview": OVERVIEW,
                    "owner": NAME,
                    "category": "General",
                    "versions": [entry, *kept],
                }
            ],
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return where


def main() -> int:
    asked = argparse.ArgumentParser(description=__doc__)
    asked.add_argument("--base", required=True, help="where the archive will be downloadable from")
    asked.add_argument("--notes", default="", help="what changed in this version")
    asked.add_argument(
        "--abi",
        default=DEFAULT_ABI,
        help="the four-part Jellyfin ABI this build declares itself loadable under",
    )
    said = asked.parse_args()

    if shutil.which("dotnet") is None:
        print("dotnet is not installed, so there is nothing to build.", file=sys.stderr)
        return 1

    build()
    number = version()
    made = archive(number, said.abi)
    where = manifest(number, made, said.base, said.notes, said.abi)
    print(f"{made.relative_to(HERE)}  {made.stat().st_size} bytes")
    print(f"{where.relative_to(HERE)}  repository address: {said.base.rstrip('/')}/manifest.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
