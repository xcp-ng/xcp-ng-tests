from __future__ import annotations

import pytest

from lib.common import InterruptShield, vm_image, wait_for
from lib.host import Host
from lib.sr import SR
from lib.vdi import VDI, ImageFormat
from lib.vm import VM
from tests.storage import (
    import_running_vm,
    live_resize_integrity,
    live_resize_paused_vm,
    live_resize_refused,
    live_resize_refused_during_migration,
    try_to_create_sr_with_missing_device,
    vdi_is_open,
    vdi_on_boot_reset,
)

# Requirements:
# - one XCP-ng host with an additional unused 4KiB disk for the SR
# - a second host with a local SR for the live resize test with a storage migration
# - sm, blktap and xapi with live VDI resize (see LIVE_RESIZE_MIN_VERSIONS) for the live resize tests

@pytest.mark.usefixtures("largeblock_sr")
class TestLARGEBLOCKSR:
    @pytest.mark.quicktest
    def test_quicktest(self, largeblock_sr: SR) -> None:
        largeblock_sr.run_quicktest()

    def test_vdi_is_not_open(self, vdi_on_largeblock_sr: VDI) -> None:
        assert not vdi_is_open(vdi_on_largeblock_sr)

    def test_vdi_image_format(self, vdi_on_largeblock_sr: VDI, image_format: ImageFormat) -> None:
        fmt = vdi_on_largeblock_sr.get_image_format()
        # feature-detect: if the SM doesn't report image-format, skip this check
        if not fmt:
            pytest.skip("SM does not report sm-config:image-format; skipping format check")
        assert fmt == image_format

    @pytest.mark.small_vm # run with a small VM to test the features
    @pytest.mark.big_vm # and ideally with a big VM to test it scales
    def test_start_and_shutdown_VM(self, vm_on_largeblock_sr: VM) -> None:
        vm = vm_on_largeblock_sr
        vm.start()
        vm.wait_for_os_booted()
        vm.shutdown(verify=True)

    @pytest.mark.small_vm
    @pytest.mark.big_vm
    def test_snapshot(self, vm_on_largeblock_sr: VM) -> None:
        vm = vm_on_largeblock_sr
        vm.start()
        vm.wait_for_os_booted()
        vm.test_snapshot_on_running_vm()
        vm.shutdown(verify=True)

    @pytest.mark.small_vm
    def test_vdi_on_boot_reset(self, vm_on_largeblock_sr: VM, interrupt_shield: InterruptShield) -> None:
        vdi_on_boot_reset(vm_on_largeblock_sr, interrupt_shield)

    @pytest.mark.small_vm
    @pytest.mark.usefixtures('online_vdi_resize')
    @pytest.mark.parametrize("cbt", [False, True], ids=["no_cbt", "cbt"])
    def test_live_resize_vdi(self, storage_test_vm: VM, largeblock_sr: SR, image_format: ImageFormat,
                             interrupt_shield: InterruptShield, cbt: bool) -> None:
        live_resize_integrity(storage_test_vm, largeblock_sr, image_format, interrupt_shield, cbt=cbt)

    @pytest.mark.small_vm
    @pytest.mark.usefixtures('online_vdi_resize')
    def test_live_resize_vdi_refused(self, storage_test_vm: VM, largeblock_sr: SR, image_format: ImageFormat,
                                     interrupt_shield: InterruptShield) -> None:
        live_resize_refused(storage_test_vm, largeblock_sr, image_format, interrupt_shield)

    @pytest.mark.small_vm
    @pytest.mark.usefixtures('online_vdi_resize')
    def test_live_resize_vdi_paused_vm(self, vm_on_largeblock_sr: VM, largeblock_sr: SR, image_format: ImageFormat,
                                       interrupt_shield: InterruptShield) -> None:
        live_resize_paused_vm(vm_on_largeblock_sr, largeblock_sr, image_format, interrupt_shield)

    @pytest.mark.small_vm
    @pytest.mark.usefixtures('online_vdi_resize')
    def test_live_resize_vdi_during_storage_migration(self, host: Host, hostA2: Host, local_sr_on_hostA2: SR,
                                                      largeblock_sr: SR, vm_ref: str, image_format: ImageFormat,
                                                      interrupt_shield: InterruptShield) -> None:
        vm = import_running_vm(host, vm_ref, largeblock_sr, interrupt_shield)
        live_resize_refused_during_migration(vm, largeblock_sr, image_format, interrupt_shield, dest_host=hostA2,
                                             dest_sr=local_sr_on_hostA2)

    # *** tests with reboots (longer tests).

    @pytest.mark.reboot
    @pytest.mark.small_vm
    def test_reboot(self, host: Host, largeblock_sr: SR, vm_on_largeblock_sr: VM) -> None:
        sr = largeblock_sr
        vm = vm_on_largeblock_sr
        host.reboot(verify=True)
        wait_for(sr.all_pbds_attached, "Wait for PBD attached")
        # start the VM as a way to check that the underlying SR is operational
        vm.start()
        vm.wait_for_os_booted()
        vm.shutdown(verify=True)

    # *** End of tests with reboots
