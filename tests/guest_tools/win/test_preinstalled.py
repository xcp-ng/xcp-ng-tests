from __future__ import annotations

import pytest

import logging

from data import WIN_PREINSTALLED_TOOLS
from lib.common import is_uuid, strtobool
from lib.host import Host
from lib.vm import VM

from .reliability import GuestToolsReliability, ToolsVM

from typing import Generator

# Requirements:
# - XCP-ng >= 8.2.
# - For test_reporting_after_suspend: the pool's suspend-image-SR.
# - Live migration on the same host temporarily needs ~2x the VM's memory.
#
# From --vm parameter (a uuid):
# - A Windows VM with Xen PV drivers and guest agent ALREADY INSTALLED and working (e.g. a dev build
#   installed by hand), reporting its IP through the management agent, and otherwise meeting the
#   requirements in test_nondestructive.py (user "root", Git Bash, OpenSSH).
#
# The tests run IN SITU, on that VM itself, whatever data.CACHE_IMPORTED_VM says: no clone, no
# snapshot, and the VM is started if needed and left running. The operations are transient (VIF
# unplug/plug, pause, suspend, migration to the same host, xeniface disable/enable); the teardown
# tries to bring the VM back to running with its VIFs plugged and xeniface enabled if a test stops
# halfway.
#
# Specific configuration:
# - data.WIN_PREINSTALLED_TOOLS["expected_versions"]: the PV-drivers-version keys and values the
#   installed drivers must report, as in data.WIN_GUEST_TOOLS_ISOS. Empty: only check that the tools
#   work.
#
# No guest tools ISO is needed. The tests themselves are in reliability.py, shared with
# test_nondestructive.py.


@pytest.fixture(scope="module")
def imported_vm(host: Host, vm_ref: str) -> VM:
    """Override of the global fixture: use the given VM in situ, never import, clone or destroy it."""
    if not is_uuid(vm_ref):
        pytest.fail(f"--vm must be the uuid of a VM with the drivers already installed, got {vm_ref!r}")
    vm = VM(vm_ref, host)
    logging.info(f">> Use VM {vm_ref} ({vm.name()}) in situ")
    return vm
    # no teardown: the VM is left as is


def restore_vm(vm: VM) -> None:
    """Best effort: bring the VM back to running with its VIFs plugged and xeniface enabled."""
    steps = [
        ("unpause", lambda: vm.unpause() if vm.is_paused() else None),
        ("resume", lambda: vm.resume() if vm.is_suspended() else None),
        ("plug VIFs", lambda: [vif.plug() for vif in vm.vifs() if not strtobool(vif.param_get("currently-attached"))]),
        ("enable xeniface", lambda: vm.execute_powershell_script(
            r'Enable-PnpDevice "XENBUS\VEN_XN&DEV_IFACE\_" -Confirm:$false')),
    ]
    for name, step in steps:
        try:
            step()
        except Exception as e:
            logging.warning(f"<< Restore VM: {name} failed: {e}")


class TestGuestToolsWindowsPreinstalled(GuestToolsReliability):
    @pytest.fixture(scope="class")
    def tools_vm(self, running_vm: VM) -> Generator[ToolsVM, None, None]:
        expected_versions = WIN_PREINSTALLED_TOOLS.get("expected_versions")
        if not expected_versions:
            logging.warning("No WIN_PREINSTALLED_TOOLS expected_versions: driver versions are not checked")
        assert running_vm.are_windows_tools_working(), "PV drivers must already be installed and working"
        yield ToolsVM(running_vm, expected_versions)
        restore_vm(running_vm)
