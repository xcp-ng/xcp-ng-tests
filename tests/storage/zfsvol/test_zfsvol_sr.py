from __future__ import annotations

import pytest

import logging

from lib import config
from lib.commands import SSHCommandFailed
from lib.common import MAX_VDI_SIZE, GiB, InterruptShield, KiB, MiB, vm_image, wait_for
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
    vdi_on_boot_reset,
    xva_export_import,
)

# Requirements:
# - one XCP-ng host >= 8.3 with an additional unused disk for the SR
# - access to XCP-ng RPM repository from the host

pytestmark = pytest.mark.usefixtures("host_at_least_8_3")


@pytest.mark.usefixtures("zfsvol_sr")
@pytest.mark.xfail_on_xcpng_9_0("TBD package xcp-ng-xapi-storage-volume-zfsvol is not available")
class TestZfsvolVm:

    @pytest.mark.xfail
    @pytest.mark.quicktest
    def test_quicktest(self, zfsvol_sr: SR) -> None:
        zfsvol_sr.run_quicktest()

    @pytest.mark.small_vm # run with a small VM to test the features
    @pytest.mark.big_vm # and ideally with a big VM to test it scales
    def test_start_and_shutdown_VM(self, vm_on_zfsvol_sr: VM) -> None:
        vm = vm_on_zfsvol_sr
        vm.start()
        vm.wait_for_os_booted()
        vm.shutdown(verify=True)

    @pytest.mark.xfail # needs support for destroying snapshots
    @pytest.mark.small_vm
    @pytest.mark.big_vm
    def test_snapshot(self, vm_on_zfsvol_sr: VM) -> None:
        vm = vm_on_zfsvol_sr
        vm.start()
        try:
            vm.wait_for_os_booted()
            vm.test_snapshot_on_running_vm()
        finally:
            vm.shutdown(verify=True)

    @pytest.mark.small_vm
    @pytest.mark.parametrize("vdi_op", ["snapshot"])  # "clone" requires a snapshot
    @pytest.mark.skip("zfsvol doesn't provide vhd-parent")
    def test_coalesce(self, storage_test_vm: VM, vdi_on_zfsvol_sr: VDI, vdi_op: CoalesceOperation,
                      interrupt_shield: InterruptShield, image_format: ImageFormat) -> None:
        coalesce_integrity(storage_test_vm, vdi_on_zfsvol_sr, vdi_op, interrupt_shield, image_format)

    @pytest.mark.small_vm
    @pytest.mark.disk_throughput_intensive
    def test_full_vdi_write(self, storage_test_vm: VM, vdi_on_zfsvol_sr: VDI,
                            interrupt_shield: InterruptShield) -> None:
        full_vdi_write(storage_test_vm, vdi_on_zfsvol_sr, interrupt_shield)

    @pytest.mark.small_vm
    @pytest.mark.xfail(reason="not implemented yet")
    def test_invalid_vdi_size(self, zfsvol_sr: SR, image_format: ImageFormat) -> None:
        with pytest.raises(SSHCommandFailed) as excinfo:
            zfsvol_sr.create_vdi(virtual_size=MAX_VDI_SIZE[image_format] + 1)
        assert 'VDI Invalid size' in excinfo.value.stdout

    @pytest.mark.xfail # Failing on Exception "Only snapshots can be cloned!"
    @pytest.mark.small_vm
    @pytest.mark.parametrize("compression", ["none", "gzip", "zstd"])
    def test_xva_export_import(self, vm_on_zfsvol_sr: VM, compression: XVACompression, temp_large_dir: TempLargeDir,
                               interrupt_shield: InterruptShield, image_format: ImageFormat) -> None:
        if config.write_volume_cap(image_format) > 20 * GiB:
            pytest.skip("Skipping large VDI test (known performance issue)")
        xva_export_import(vm_on_zfsvol_sr, compression, temp_large_dir, interrupt_shield, image_format)

    @pytest.mark.xfail # Failing on Exception "Only snapshots can be cloned!"
    @pytest.mark.small_vm
    def test_xva_export_import_with_snapshot(self, vm_on_zfsvol_sr: VM, temp_large_dir: TempLargeDir,
                                             interrupt_shield: InterruptShield, image_format: ImageFormat) -> None:
        if config.write_volume_cap(image_format) > 20 * GiB:
            pytest.skip("Skipping large VDI test (known performance issue)")
        xva_export_import(vm_on_zfsvol_sr, 'zstd', temp_large_dir, interrupt_shield, image_format, with_snapshot=True)

    @pytest.mark.small_vm
    def test_vdi_export_import(self, storage_test_vm: VM, zfsvol_sr: SR, image_format: ImageFormat,
                               temp_large_dir: TempLargeDir, interrupt_shield: InterruptShield) -> None:
        if image_format == 'qcow2' and config.volume_size(image_format) > 20 * GiB:
            pytest.skip("Skipping large VDI test (known performance issue)")
        vm = storage_test_vm
        sr = zfsvol_sr
        vdi_export_import(vm, sr, image_format, temp_large_dir, interrupt_shield)

    @pytest.mark.small_vm
    @pytest.mark.skip(reason="not supported (XCPNG-3984)")
    def test_vdi_on_boot_reset(self, vm_on_zfsvol_sr: VM, interrupt_shield: InterruptShield) -> None:
        vdi_on_boot_reset(vm_on_zfsvol_sr, interrupt_shield)

    # *** tests with reboots (longer tests).

    @pytest.mark.reboot
    @pytest.mark.small_vm
    def test_reboot(self, vm_on_zfsvol_sr: VM, host: Host, zfsvol_sr: SR) -> None:
        sr = zfsvol_sr
        vm = vm_on_zfsvol_sr
        host.reboot(verify=True)
        wait_for(sr.all_pbds_attached, "Wait for PBD attached")
        # start the VM as a way to check that the underlying SR is operational
        vm.start()
        vm.wait_for_os_booted()
        vm.shutdown(verify=True)

    # *** End of tests with reboots
