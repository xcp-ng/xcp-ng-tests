import pytest

from lib.host import Host

# Functional tests for the tzdata package: the zone data in dom0 must give
# the UTC offsets that the law sets for each zone.
#
# Requirements:
# - an XCP-ng host (--hosts) with tzdata >= 2026e

ZONEINFO = "/usr/share/zoneinfo"

# Timestamps in winter and in summer of the northern hemisphere.
JAN_2027 = 1800014400  # 2027-01-15T12:00:00Z
JUL_2027 = 1815652800  # 2027-07-15T12:00:00Z

# zone -> (offset in January 2027, offset in July 2027)
EXPECTED_OFFSETS = {
    # A few TZ affected with updates between 2026b-2026f:
    "America/Vancouver": ("-0700", "-0700"),  # British Columbia
    "America/Edmonton": ("-0600", "-0600"),   # Alberta
    "America/Inuvik": ("-0600", "-0600"),     # Northwest Territories
    "America/Winnipeg": ("-0500", "-0500"),   # Manitoba
    "Africa/Casablanca": ("+0000", "+0000"),  # Morocco
    "Africa/El_Aaiun": ("+0000", "+0000"),    # Western Sahara
    # Control zones with no change in 2026.
    "Europe/Paris": ("+0100", "+0200"),
    "America/Caracas": ("-0400", "-0400"),
    "America/Guayaquil": ("-0500", "-0500"),
}

@pytest.mark.parametrize("zone", sorted(EXPECTED_OFFSETS))
def test_tzdata_zone_offsets(host: Host, zone: str) -> None:
    # An unknown TZ value makes date use UTC with no error, so make sure
    # that the zone file exists first.
    host.ssh(f"test -f {ZONEINFO}/{zone}")
    offsets = tuple(
        host.ssh(f"TZ=:{ZONEINFO}/{zone} date -d @{ts} +%z").strip()
        for ts in (JAN_2027, JUL_2027)
    )
    assert offsets == EXPECTED_OFFSETS[zone], (
        f"{zone}: expected (January, July) offsets {EXPECTED_OFFSETS[zone]}, got {offsets}"
    )
