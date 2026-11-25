"""What every reader of an uploaded zip checks before unpacking a file of it."""

from __future__ import annotations

import zipfile
from collections.abc import Iterable


class Encrypted(Exception):
    """The archive is locked with a password."""


class TooLarge(Exception):
    """The archive holds more than this reader takes in one upload."""


def check(infos: Iterable[zipfile.ZipInfo], cap: int) -> None:
    """Raise :class:`Encrypted` or :class:`TooLarge` unless these files can be read whole."""
    infos = list(infos)
    if any(info.flag_bits & 0x1 for info in infos):
        raise Encrypted
    # What comes out, not what went in: decompression bombs hide in the ratio.
    if sum(info.file_size for info in infos) > cap:
        raise TooLarge
