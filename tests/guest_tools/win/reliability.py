from __future__ import annotations

import pytest

import logging
import time

from data import WIN_RELIABILITY_ITERATIONS
from lib.common import strtobool, wait_for
from lib.vm import VM
from lib.windows import (
    check_vm_clipboard,
    check_vm_distro,
    vif_has_rss,
    wait_for_vm_running_and_ssh_up_without_tools,
)
from lib.windows.guest_tools import check_driver_versions

from typing import Mapping, NamedTuple

# Shared driver reliability tests, run by test classes that differ only in how the VM gets its PV
# drivers. Subclasses named Test* provide a class-scoped `tools_vm` fixture returning a ToolsVM:
# - test_nondestructive.py: tools installed from the guest tools ISO under test;
# - test_preinstalled.py: drivers already installed in the VM given with --vm (e.g. a dev build).
#
# data.WIN_RELIABILITY_ITERATIONS sets the number of iterations of the loops.


class ToolsVM(NamedTuple):
    vm: VM
    # Driver versions to check after each operation; None or empty: only check that the tools work.
    expected_versions: Mapping[str, str] | None


def check_tools_reporting(tools_vm: ToolsVM) -> None:
    vm = tools_vm.vm
    check_driver_versions(vm, tools_vm.expected_versions)
    check_vm_distro(vm)
    check_vm_clipboard(vm)


def wait_and_check_tools_reporting(tools_vm: ToolsVM) -> None:
    wait_for_vm_running_and_ssh_up_without_tools(tools_vm.vm)
    check_tools_reporting(tools_vm)


@pytest.mark.multi_vms
@pytest.mark.usefixtures("windows_vm")
class GuestToolsReliability:
    def test_drivers_detected(self, tools_vm: ToolsVM) -> None:
        pass

    @pytest.mark.parametrize("force", (False, True))
    def test_vif_replug(self, tools_vm: ToolsVM, force: bool) -> None:
        vm = tools_vm.vm
        for _iter in range(WIN_RELIABILITY_ITERATIONS):
            vifs = vm.vifs()
            for vif in vifs:
                assert strtobool(vif.param_get("currently-attached"))
                vif.unplug(force=force)
                vif.plug()
            wait_for(vm.is_ssh_up, "Wait for SSH up")
        for vif in vm.vifs():
            assert vif_has_rss(vif)

    def test_rss(self, tools_vm: ToolsVM) -> None:
        """
        Receive-side scaling is known to be broken on some driver versions.

        Test that RSS is functional for each NIC.
        """
        vm = tools_vm.vm
        vifs = vm.vifs()
        for vif in vifs:
            assert vif_has_rss(vif)

    def test_reporting_after_xeniface_disable(self, tools_vm: ToolsVM) -> None:
        vm = tools_vm.vm
        for _iter in range(WIN_RELIABILITY_ITERATIONS):
            logging.info("Disable Xeniface")
            vm.execute_powershell_script(r'Disable-PnpDevice "XENBUS\VEN_XN&DEV_IFACE\_" -Confirm:$false')
            vm.xenstore_rm("data/os_distro", accept_unknown_key=True)
            logging.info("Enable Xeniface")
            vm.execute_powershell_script(r'Enable-PnpDevice "XENBUS\VEN_XN&DEV_IFACE\_" -Confirm:$false')
            check_tools_reporting(tools_vm)

    def test_reporting_after_migration(self, tools_vm: ToolsVM) -> None:
        vm = tools_vm.vm
        residence = vm.get_residence_host()
        for _iter in range(WIN_RELIABILITY_ITERATIONS):
            vm.migrate(residence)
            wait_and_check_tools_reporting(tools_vm)

    @pytest.mark.parametrize("pause_secs", (0, 60))
    def test_reporting_after_pause(self, tools_vm: ToolsVM, pause_secs: int) -> None:
        vm = tools_vm.vm
        for _iter in range(WIN_RELIABILITY_ITERATIONS):
            vm.pause(verify=True)
            time.sleep(pause_secs)
            vm.unpause()
            wait_and_check_tools_reporting(tools_vm)

    def test_reporting_after_suspend(self, tools_vm: ToolsVM) -> None:
        """Needs the pool's suspend-image-SR."""
        vm = tools_vm.vm
        for _iter in range(WIN_RELIABILITY_ITERATIONS):
            vm.suspend(verify=True)
            vm.resume()
            wait_and_check_tools_reporting(tools_vm)

    def test_xenvbd_unmap(self, tools_vm: ToolsVM) -> None:
        """Xenvbd must always advertise unmap to allow migration between backends with different discard support."""
        vm = tools_vm.vm
        trim_supported = strtobool(
            vm.execute_powershell_script(r'''$null -ne (fsutil fsinfo sectorInfo C: |
Select-String "Trim Supported")''')
        )
        assert trim_supported

    def test_xenvbd_ssd(self, tools_vm: ToolsVM) -> None:
        """Xenvbd must always advertise as SSD to avoid unnecessary defragging by Windows."""
        vm = tools_vm.vm
        is_ssd = strtobool(
            # We have to filter Get-PhysicalDisk instead of piping directly from Get-Disk since direct Get-PhysicalDisk
            # by ID doesn't work on Server 2016.
            vm.execute_powershell_script(
                r'''$disk = Get-Partition -DriveLetter ($Env:SystemDrive[0]) | Get-Disk;
(Get-PhysicalDisk | Where-Object UniqueId -eq $disk.UniqueId).MediaType -eq "SSD"'''
            )
        )
        assert is_ssd
