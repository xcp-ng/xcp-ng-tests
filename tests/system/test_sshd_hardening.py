import pytest

from lib.common import skip_if_package_older_than
from lib.host import Host

# Checks the hardening directives of the packaged XCP-ng sshd_config.
# Requirements:
# - an XCP-ng host (--hosts) >= 8.3, with OpenSSH >= 9.9p1

# sshd -T keyword -> expected value
HARDENING_SETTINGS = {
    "logingracetime": "60",
    "maxauthtries": "3",
    "permitemptypasswords": "no",
    "kbdinteractiveauthentication": "no",
    "gssapiauthentication": "no",
    "gssapicleanupcredentials": "no",
    "x11forwarding": "no",
    # only local TCP forwarding (ssh -L) is allowed...
    "disableforwarding": "no",
    "allowtcpforwarding": "local",
    "allowagentforwarding": "no",
    "allowstreamlocalforwarding": "no",
    # ... and only towards the host loopback
    "permitopen": "localhost:* 127.0.0.1:* [::1]:*",
    "authorizedkeysfile": ".ssh/authorized_keys",
}

# settings whose value doesn't match the above on XCP-ng 9.0
XCPNG_9_0_FAILURES = {
    "logingracetime",
    "maxauthtries",
    "gssapiauthentication",
    "x11forwarding",
    "allowtcpforwarding",
    "allowagentforwarding",
    "allowstreamlocalforwarding",
    "permitopen",
}

@pytest.fixture(scope="module")
def sshd_effective_config(host: Host) -> dict[str, str]:
    config = {}
    for line in host.ssh("sshd -T").splitlines():
        key, _, value = line.partition(" ")
        config[key] = value
    return config

@pytest.mark.parametrize(
    "keyword,expected",
    [
        pytest.param(
            keyword,
            expected,
            marks=pytest.mark.xfail_on_xcpng_9_0("TBD openssh config not decided yet")
            if keyword in XCPNG_9_0_FAILURES else (),
        )
        for keyword, expected in HARDENING_SETTINGS.items()
    ],
    ids=list(HARDENING_SETTINGS),
)
def test_hardening_setting(host: Host, sshd_effective_config: dict[str, str], keyword: str, expected: str) -> None:
    skip_if_package_older_than(host, "openssh", "9.9")
    assert sshd_effective_config.get(keyword) == expected
