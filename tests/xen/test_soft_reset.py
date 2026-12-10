import pytest

import json
import logging
import os

from lib.host import Host

from typing import Generator

# Requirements:
# From --hosts parameter:
# - host: XCP-ng host with Xen 4.17, and python3 in dom0
#
# Soft reset of an HVM domain (XSA-548, CVE-2026-142565): arch_domain_soft_reset() used to put a reference on
# the shared_info page that it might have failed to take. The check, in scripts/soft_reset_check.py, creates an
# empty HVM domain which no toolstack knows about and never runs, and soft resets it from dom0 with shared_info
# mapped in its p2m, unmapped, and mapped again. Each soft reset must succeed without crashing the domain, the
# shared_info frame must be replaced by a new page in the p2m while shared_info itself stays the same page, and
# the reference counts of the domain's Xen heap pages must be unchanged.
#
# The XSA-548 check reaches the failure path fixed by the XSA: the frame where shared_info is mapped is released
# with XENMEM_decrease_reservation, as a guest can do, which leaves shared_info with a reference count of 0. A
# fixed Xen must then refuse the soft reset with EILSEQ. On a vulnerable Xen, this underflows the reference count
# of shared_info (release build) or panics the host (debug build): only run it on hosts that can be rebooted.
#
# The check triggers the 'q' debug key, which dumps the state of all domains on the Xen console.

SCRIPT = os.path.join(os.path.dirname(__file__), 'scripts', 'soft_reset_check.py')

@pytest.fixture(scope='module')
def soft_reset_script(host: Host) -> Generator[str, None, None]:
    if not host.binary_exists('python3'):
        pytest.skip(f"python3 is required in dom0 of {host}")
    xen = {key.strip(): value.strip()
           for key, value in (line.split(':', 1) for line in host.ssh('xl info').splitlines() if ':' in line)}
    xen_version = f"{xen['xen_major']}.{xen['xen_minor']}"
    if xen_version != '4.17':
        # The script hardcodes struct xen_domctl_createdomain for this version
        pytest.skip(f"the soft reset check only supports Xen 4.17, {host} runs Xen {xen_version}")
    workdir = host.ssh('mktemp -d /root/soft-reset-check.XXXXXX')
    host.scp(SCRIPT, f'{workdir}/soft_reset_check.py')
    yield f'{workdir}/soft_reset_check.py'
    host.ssh(f'rm -rf {workdir}')

def run_check(host: Host, script: str, command: str) -> None:
    out = host.ssh(f'timeout 300 python3 {script} {command}')
    lines = out.strip().splitlines()
    assert lines, f"no output from the soft reset check {command}"
    result = json.loads(lines[-1])
    for info in result['info']:
        logging.info(f"[{host}] {command}: {info}")
    assert not result['failures'], f"{command}: " + '; '.join(result['failures'])

def test_hvm_soft_reset(host: Host, soft_reset_script: str) -> None:
    run_check(host, soft_reset_script, 'regression')

def test_hvm_soft_reset_released_shared_info(host: Host, soft_reset_script: str) -> None:
    # XSA-548: a vulnerable host is left with a corrupted reference count, or panics with a debug hypervisor
    run_check(host, soft_reset_script, 'xsa-548')
