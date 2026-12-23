import pytest

import re

from packaging import version

import lib.commands as commands
from lib.common import strtobool, wait_for
from lib.host import Host
from lib.netutil import wrap_ip

from typing import Generator

# These tests are meant to test an host fileserver behavior.
#
# Requirements:
# - an XCP-ng host >= 8.2 with latest updates (and >= 8.3 for the HSTS test).
#   For the redirect test, XAPI's `website-https-only` must be false, as XCP-ng configures it:
#   when true, XAPI answers HTTP requests with 403 instead of redirecting them to HTTPS.
#   This is unrelated to the host's `https-only` field: when true, XAPI closes port 80 in the
#   firewall, and the redirect test checks that instead.

@pytest.fixture(scope='function')
def host_with_hsts(host: Host) -> Generator[Host, None, None]:
    host.enable_hsts_header()
    yield host
    host.disable_hsts_header()

def _header_equal(header: str, name: str, value: str) -> bool:
    regex = fr"{name}:\s?{re.escape(value)}"
    return re.match(regex, header) is not None

def _https_only(host: Host) -> bool:
    # The `https-only` host field was added in XAPI 25.38: XCP-ng 8.2 does not have it
    if host.xcp_version < version.parse("8.3"):
        return False
    return strtobool(host.param_get('https-only'))

def test_fileserver_redirect_https(host: Host) -> None:
    path = "/path/to/dir/file.txt"
    ip = wrap_ip(host.hostname_or_ip)
    if _https_only(host):
        # XAPI closes port 80 in the firewall, which rejects the connection: curl's exit code 7
        res = commands.local_cmd(["curl", "-s", "-i", "--connect-timeout", "10", "http://" + ip + path],
                                 check=False)
        assert res.returncode == 7, f"port 80 should be closed with https-only, curl returned {res.returncode}"
        return
    res = commands.local_cmd(["curl", "-s", "-i", "http://" + ip + path])
    lines = res.stdout.splitlines()
    assert lines[0].strip() == "HTTP/1.1 301 Moved Permanently"
    assert _header_equal(lines[2], "location", "https://" + ip + path)

@pytest.mark.usefixtures("host_at_least_8_3")
class TestHSTS:
    HSTS_HEADER_NAME = "strict-transport-security"
    HSTS_HEADER_VALUE = "max-age=63072000"

    @staticmethod
    def __get_header(host: Host) -> list[str]:
        def get_or_none() -> list[str] | None:
            res = commands.local_cmd(["curl", "-s", "-XGET", "-k", "-I", "https://"
                                      + wrap_ip(host.hostname_or_ip)], check=False)
            if res.returncode != 0:
                return None
            return res.stdout.splitlines()
        headers = wait_for(get_or_none)
        assert headers is not None
        return headers

    def test_fileserver_hsts_default(self, host: Host) -> None:
        # By default HSTS header should not be set
        for line in TestHSTS.__get_header(host):
            assert not _header_equal(line, TestHSTS.HSTS_HEADER_NAME, TestHSTS.HSTS_HEADER_VALUE)

    def test_fileserver_hsts(self, host_with_hsts: Host) -> None:
        hsts_header_found = False

        for line in TestHSTS.__get_header(host_with_hsts):
            if _header_equal(line, TestHSTS.HSTS_HEADER_NAME, TestHSTS.HSTS_HEADER_VALUE):
                hsts_header_found = True
                break

        assert hsts_header_found
