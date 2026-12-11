from __future__ import annotations

import pytest

from packaging import version

from lib.commands import SSHCommandFailed
from lib.common import MAX_VDI_SIZE, InterruptShield, vm_image, wait_for
from lib.host import Host
from lib.sr import SR
from lib.vdi import VDI, ImageFormat
from lib.vm import VM
from tests.storage import (
    CoalesceOperation,
    TempLargeDir,
    XVACompression,
    coalesce_integrity,
    full_vdi_write,
    vdi_export_import,
    vdi_is_open,
    vdi_on_boot_reset,
    xva_export_import,
)

# Requirements:
# - one XCP-ng host >= 8.2
# - a valid lvmoiscsi config

@pytest.mark.usefixtures('image_format')
@pytest.mark.usefixtures("lvmoiscsi_sr")
@pytest.mark.thick_provisioned
class TestLVMOISCSISR:
    @pytest.mark.quicktest
    def test_quicktest(self, lvmoiscsi_sr: SR) -> None:
        # On XCP-ng 9.0, quicktest fails on the hosts other than the master, and leaves their datapaths
        # in xapi. xapi then refuses to unplug the PBDs until the hosts reboot, so the SR leaks and breaks
        # the next tests. Skip the test rather than xfail it.
        if lvmoiscsi_sr.pool.master.xcp_version >= version.parse("8.99"):
            pytest.skip("TBD the LUN is only in the master's LVM devices file")
        lvmoiscsi_sr.run_quicktest()

    def test_vdi_is_not_open(self, vdi_on_lvmoiscsi_sr: VDI) -> None:
        assert not vdi_is_open(vdi_on_lvmoiscsi_sr)

    @pytest.mark.small_vm # run with a small VM to test the features
    @pytest.mark.big_vm # and ideally with a big VM to test it scales
    @pytest.mark.xfail_on_xcpng_9_0("TBD the LUN is only in the master's LVM devices file")
    def test_start_and_shutdown_VM(self, vm_on_lvmoiscsi_sr: VM) -> None:
        vm = vm_on_lvmoiscsi_sr
        vm.start()
        vm.wait_for_os_booted()
        vm.shutdown(verify=True)

    @pytest.mark.small_vm
    @pytest.mark.big_vm
    @pytest.mark.xfail_on_xcpng_9_0("TBD the LUN is only in the master's LVM devices file")
    def test_snapshot(self, vm_on_lvmoiscsi_sr: VM) -> None:
        vm = vm_on_lvmoiscsi_sr
        vm.start()
        try:
            vm.wait_for_os_booted()
            vm.test_snapshot_on_running_vm()
        finally:
            vm.shutdown(verify=True)

    @pytest.mark.small_vm
    @pytest.mark.parametrize("vdi_op", ["snapshot", "clone"])
    def test_coalesce(self, storage_test_vm: VM, vdi_on_lvmoiscsi_sr: VDI, vdi_op: CoalesceOperation,
                      interrupt_shield: InterruptShield, image_format: ImageFormat) -> None:
        coalesce_integrity(storage_test_vm, vdi_on_lvmoiscsi_sr, vdi_op, interrupt_shield, image_format)

    @pytest.mark.small_vm
    @pytest.mark.disk_throughput_intensive
    def test_full_vdi_write(self, storage_test_vm: VM, vdi_on_lvmoiscsi_sr: VDI,
                            interrupt_shield: InterruptShield) -> None:
        full_vdi_write(storage_test_vm, vdi_on_lvmoiscsi_sr, interrupt_shield)

    @pytest.mark.small_vm
    def test_invalid_vdi_size(self, lvmoiscsi_sr: SR, image_format: ImageFormat) -> None:
        with pytest.raises(SSHCommandFailed) as excinfo:
            lvmoiscsi_sr.create_vdi(virtual_size=MAX_VDI_SIZE[image_format] + 1)
        assert 'VDI Invalid size' in excinfo.value.stdout

    @pytest.mark.small_vm
    @pytest.mark.parametrize("compression", ["none", "gzip", "zstd"])
    @pytest.mark.xfail_on_xcpng_9_0("TBD the LUN is only in the master's LVM devices file")
    def test_xva_export_import(self, vm_on_lvmoiscsi_sr: VM, compression: XVACompression, temp_large_dir: TempLargeDir,
                               interrupt_shield: InterruptShield, image_format: ImageFormat) -> None:
        xva_export_import(vm_on_lvmoiscsi_sr, compression, temp_large_dir, interrupt_shield, image_format)

    @pytest.mark.small_vm
    @pytest.mark.xfail_on_xcpng_9_0("TBD the LUN is only in the master's LVM devices file")
    def test_xva_export_import_with_snapshot(self, vm_on_lvmoiscsi_sr: VM, temp_large_dir: TempLargeDir,
                                             interrupt_shield: InterruptShield, image_format: ImageFormat) -> None:
        xva_export_import(vm_on_lvmoiscsi_sr, 'zstd', temp_large_dir, interrupt_shield, image_format,
                          with_snapshot=True)

    @pytest.mark.small_vm
    def test_vdi_export_import(self, storage_test_vm: VM, lvmoiscsi_sr: SR, image_format: ImageFormat,
                               temp_large_dir: TempLargeDir, interrupt_shield: InterruptShield) -> None:
        vdi_export_import(storage_test_vm, lvmoiscsi_sr, image_format, temp_large_dir, interrupt_shield)

    @pytest.mark.small_vm
    @pytest.mark.xfail_on_xcpng_9_0("TBD the LUN is only in the master's LVM devices file")
    def test_vdi_on_boot_reset(self, vm_on_lvmoiscsi_sr: VM, image_format: ImageFormat,
                               interrupt_shield: InterruptShield, request: pytest.FixtureRequest) -> None:
        if image_format == 'qcow2':
            request.applymarker(pytest.mark.xfail(reason="on-boot reset fails with qcow2 (XCPNG-4041)"))
        vdi_on_boot_reset(vm_on_lvmoiscsi_sr, interrupt_shield)

    # *** tests with reboots (longer tests).

    @pytest.mark.reboot
    @pytest.mark.small_vm
    @pytest.mark.xfail_on_xcpng_9_0("TBD the LUN is only in the master's LVM devices file")
    def test_reboot(self, host: Host, lvmoiscsi_sr: SR, vm_on_lvmoiscsi_sr: VM) -> None:
        sr = lvmoiscsi_sr
        vm = vm_on_lvmoiscsi_sr
        host.reboot(verify=True)
        wait_for(sr.all_pbds_attached, "Wait for PBD attached")
        # start the VM as a way to check that the underlying SR is operational
        vm.start(on=host.uuid)
        vm.wait_for_os_booted()
        vm.shutdown(verify=True)

    # *** End of tests with reboots
