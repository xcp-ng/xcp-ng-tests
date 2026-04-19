"""Size constants and parsing helpers."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum, auto

from typing import TYPE_CHECKING, TypeAlias

if TYPE_CHECKING:
    from lib.vdi import ImageFormat

KiB = 2**10
MiB = KiB**2
GiB = KiB**3
TiB = KiB**4

VHD_MAX = 2040 * GiB
QCOW2_MAX = 16 * TiB - 2561 * MiB

MAX_VDI_SIZE: dict[ImageFormat, int] = {'qcow2': QCOW2_MAX, 'vhd': VHD_MAX}

_SYMBOLIC_SIZES: dict[str, int] = {
    'VHD_MAX': VHD_MAX,
    'QCOW2_MAX': QCOW2_MAX,
}


def parse_size(size_str: str) -> int:
    """
    Parse a size string like "2.5TiB", "1GiB", "1024", "VHD_MAX", or "QCOW2_MAX".
    """
    symbolic = _SYMBOLIC_SIZES.get(size_str.strip().upper())
    if symbolic is not None:
        return symbolic
    try:
        return int(size_str)
    except ValueError:
        pass

    size_str = size_str.strip()
    for unit, multiplier in [('TiB', TiB), ('GiB', GiB), ('MiB', MiB), ('KiB', KiB)]:
        if size_str.endswith(unit):
            try:
                return int(float(size_str[:-len(unit)].strip()) * multiplier)
            except ValueError:
                pass

    raise ValueError(f"Cannot parse size: {size_str}")

class FormatMax(Enum):
    FORMAT_MAX = auto()

@dataclass(frozen=True)
class Percent:
    pct: float

VolumeSizeSpec: TypeAlias = int | FormatMax
WriteCapSpec: TypeAlias = int | Percent | FormatMax

def parse_volume_size(size_str: str) -> VolumeSizeSpec:
    """
    Parse a --volume-size value like "1GiB", "VHD_MAX", or "FORMAT_MAX".
    FORMAT_MAX resolves per image format via MAX_VDI_SIZE.
    """
    if size_str.strip().upper() == 'FORMAT_MAX':
        return FormatMax.FORMAT_MAX
    return parse_size(size_str)

def parse_write_cap(cap_str: str) -> WriteCapSpec:
    """
    Parse a --write-volume-cap value like "2GiB", "FORMAT_MAX", or "50%".
    A percentage resolves against the resolved --volume-size for the same image format.
    """
    s = cap_str.strip()
    if s.upper() == 'FORMAT_MAX':
        return FormatMax.FORMAT_MAX
    if s.endswith('%'):
        try:
            pct = float(s[:-1].strip())
        except ValueError:
            raise ValueError(f"Cannot parse size: {cap_str}")
        if not (0 <= pct <= 100):
            raise ValueError(f"Out of range write volume cap: {cap_str}")
        return Percent(pct)
    return parse_size(cap_str)
